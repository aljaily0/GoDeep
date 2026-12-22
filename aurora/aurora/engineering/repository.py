"""Read-only repository provider port and the server-managed local directory provider.

Threat model (see docs/ENGINEERING_INTELLIGENCE.md): the caller-supplied relative path is untrusted.
Every path is validated lexically, then walked component by component with ``os.lstat``; a symlink,
junction or other reparse point on ANY component is refused. Files are only ever opened with ``"rb"``.
No subprocess, no git binary, no network: the revision is read from ``.git`` files. Absolute host
paths never leave this module (``describe()`` returns a name only).
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from aurora.swe_patch import EXCLUDED_DIRS, MAX_FILE_BYTES, MAX_FILES, MAX_TOTAL_BYTES, UnsafePath, safe_relpath
from aurora.swe_verifiers import is_protected_path

_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_HEX = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_REF = re.compile(r"^refs/[A-Za-z0-9._/\-]+$")
_EXCLUDED = frozenset(d.casefold() for d in EXCLUDED_DIRS) | {".git"}


class RepositoryError(Exception):
    """Controlled refusal. ``code`` is stable: repo_root_invalid, repo_not_found, path_invalid, path_outside_root,
    symlink_refused, path_protected, path_excluded, file_too_large, binary_file, not_a_file, not_a_directory,
    limit_exceeded, hardlink_refused."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}"[:200])
        self.code = code


@dataclass(frozen=True)
class RevisionInfo:
    commit: str | None
    ref: str | None
    content_hash: str | None
    source: str            # "git_head" | "content_hash" | "unknown"

    @property
    def label(self) -> str | None:
        """Identity used in evidence: the commit when known, else ``content:<hash>``."""
        if self.commit:
            return self.commit
        return f"content:{self.content_hash}" if self.content_hash else None

    def to_dict(self) -> dict:
        return {"commit": self.commit, "ref": self.ref, "content_hash": self.content_hash, "source": self.source}


@dataclass(frozen=True)
class FileEntry:
    path: str
    kind: Literal["file", "dir"]
    size: int


@dataclass(frozen=True)
class FileContent:
    path: str
    text: str
    sha256: str
    size: int
    total_lines: int


class RepositoryProvider(Protocol):
    """Port implemented by every repository source (local directory now; GitHub/GitLab later). Read-only."""
    provider_id: str

    def describe(self) -> dict: ...
    def revision(self) -> RevisionInfo: ...
    def list_dir(self, rel: str = "", *, max_entries: int = 500) -> list[FileEntry]: ...
    def walk(self, *, max_files: int = 5000) -> list[FileEntry]: ...
    def read_text(self, rel: str, *, max_bytes: int = 200_000) -> FileContent: ...


def _is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE)


def _rel(raw: str, *, allow_empty: bool = False) -> str:
    if allow_empty and raw in ("", "."):
        return ""
    try:
        return safe_relpath(raw)
    except UnsafePath:
        raise RepositoryError("path_invalid", "unsafe path") from None


_SHORT_NAME = re.compile(r"~\d")       # Windows 8.3 alias (ENV~1 -> .env): never accepted as a path segment


def _guard_rel(rel: str) -> None:
    segs = rel.split("/") if rel else []
    if any(_SHORT_NAME.search(s) for s in segs):
        raise RepositoryError("path_invalid", "short-name alias")
    if any(s.casefold() in _EXCLUDED for s in segs):
        raise RepositoryError("path_excluded", "excluded directory")
    if rel and is_protected_path(rel):
        raise RepositoryError("path_protected", "protected path")


class LocalDirectoryProvider:
    """Server-managed local repository: ``root`` is administratively configured, ``relative_path`` registered."""
    provider_id = "local"

    def __init__(self, root: str | Path, relative_path: str, *, name: str = "") -> None:
        rel = _rel(relative_path)
        try:
            base = Path(root).resolve(strict=True)
        except (OSError, RuntimeError):
            raise RepositoryError("repo_root_invalid", "root missing") from None
        if not base.is_dir():
            raise RepositoryError("repo_root_invalid", "root is not a directory")
        self._dir = self._descend(base, rel, "repo_not_found", must_dir=True)
        try:
            resolved = self._dir.resolve(strict=True)
        except (OSError, RuntimeError):
            raise RepositoryError("repo_not_found", "repository missing") from None
        if not resolved.is_relative_to(base):
            raise RepositoryError("path_outside_root", "repository escapes root")
        self._name = name or rel.rsplit("/", 1)[-1]

    # -- path safety ----------------------------------------------------------------------------------------
    @staticmethod
    def _descend(base: Path, rel: str, missing: str, *, must_dir: bool = False) -> Path:
        cur = base
        parts = rel.split("/") if rel else []
        for i, part in enumerate(parts):
            cur = cur / part
            try:
                st = os.lstat(cur)
            except OSError:
                raise RepositoryError(missing, "not found") from None
            if _is_link(st):
                raise RepositoryError("symlink_refused", "symlink or reparse point")
            if (must_dir or i < len(parts) - 1) and not stat.S_ISDIR(st.st_mode):
                raise RepositoryError("not_a_directory", "not a directory")
        return cur

    def _target(self, raw: str, *, allow_empty: bool = False) -> tuple[str, Path]:
        rel = _rel(raw, allow_empty=allow_empty)
        _guard_rel(rel)
        path = self._descend(self._dir, rel, "path_invalid")
        if rel:
            base, real = self._dir.resolve(strict=True), path.resolve(strict=False)
            if not real.is_relative_to(base):
                raise RepositoryError("path_outside_root", "escapes repository")
            if real.exists():            # the canonical (long) name must pass the same rules: no alias bypass
                _guard_rel(real.relative_to(base).as_posix())
        return rel, path

    # -- port -------------------------------------------------------------------------------------------------
    def describe(self) -> dict:
        return {"provider": self.provider_id, "name": self._name}

    def list_dir(self, rel: str = "", *, max_entries: int = 500) -> list[FileEntry]:
        rel, path = self._target(rel, allow_empty=True)
        if not os.path.isdir(path):
            raise RepositoryError("not_a_directory", "not a directory")
        out: list[FileEntry] = []
        for e in sorted(os.scandir(path), key=lambda x: x.name):
            child = f"{rel}/{e.name}" if rel else e.name
            try:
                _guard_rel(child)
                st = e.stat(follow_symlinks=False)
            except (RepositoryError, OSError):
                continue                                   # excluded / protected / vanished: never listed
            if _is_link(st):
                continue
            if stat.S_ISDIR(st.st_mode):
                out.append(FileEntry(child, "dir", 0))
            elif stat.S_ISREG(st.st_mode):
                out.append(FileEntry(child, "file", st.st_size))
            if len(out) >= max_entries:
                break
        return out

    def walk(self, *, max_files: int = 5000) -> list[FileEntry]:
        out: list[FileEntry] = []
        stack = [""]
        while stack:
            d = stack.pop()
            for e in self.list_dir(d, max_entries=10 ** 6):
                if e.kind == "dir":
                    stack.append(e.path)
                else:
                    out.append(e)
                    if len(out) > min(max_files, MAX_FILES):
                        raise RepositoryError("limit_exceeded", "too many files")
        return sorted(out, key=lambda f: f.path)

    def read_text(self, rel: str, *, max_bytes: int = 200_000) -> FileContent:
        rel, path = self._target(rel)
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            raise RepositoryError("not_a_file", "not a regular file")
        if st.st_nlink > 1:              # a hard link may alias a file outside the repository
            raise RepositoryError("hardlink_refused", "hard-linked file")
        if st.st_size > max_bytes:
            raise RepositoryError("file_too_large", "file too large")
        with open(path, "rb") as fh:                       # read-only, always
            data = fh.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise RepositoryError("file_too_large", "file too large")
        if b"\x00" in data[:8192]:
            raise RepositoryError("binary_file", "binary file")
        text = data.decode("utf-8", errors="replace")
        lines = text.count("\n") + (1 if text and not text.endswith("\n") else 0)
        return FileContent(rel, text, hashlib.sha256(data).hexdigest(), len(data), lines)

    # -- revision (no subprocess) ----------------------------------------------------------------------------
    def _git_file(self, *parts: str) -> str | None:
        cur = self._dir
        for part in parts:
            cur = cur / part
            try:
                st = os.lstat(cur)
            except OSError:
                return None
            if _is_link(st):
                return None
        if not stat.S_ISREG(os.lstat(cur).st_mode) or os.lstat(cur).st_size > 1_000_000:
            return None
        with open(cur, "rb") as fh:
            return fh.read().decode("utf-8", errors="replace")

    def _git_head(self) -> tuple[str | None, str | None]:
        try:
            if not stat.S_ISDIR(os.lstat(self._dir / ".git").st_mode):
                return None, None
        except OSError:
            return None, None
        head = (self._git_file(".git", "HEAD") or "").strip()
        if _HEX.match(head):
            return head, None
        if not head.startswith("ref:"):
            return None, None
        ref = head[4:].strip()
        if not _REF.match(ref) or ".." in ref:
            return None, None
        loose = (self._git_file(".git", *ref.split("/")) or "").strip()
        if _HEX.match(loose):
            return loose, ref
        for line in (self._git_file(".git", "packed-refs") or "").splitlines():
            sha, _, name = line.partition(" ")
            if name.strip() == ref and _HEX.match(sha):
                return sha, ref
        return None, ref

    def content_hash(self) -> str | None:
        """sha256 over sorted (path, sha256(bytes)); None if the repository exceeds the inspection bounds."""
        h, total = hashlib.sha256(), 0
        try:
            files = self.walk(max_files=MAX_FILES)
            for f in files:
                total += f.size
                if f.size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
                    return None
                digest = hashlib.sha256()
                target = self._target(f.path)[1]
                if os.lstat(target).st_nlink > 1:      # never readable (hardlink_refused): not part of the identity
                    continue
                with open(target, "rb") as fh:
                    for chunk in iter(lambda: fh.read(65536), b""):
                        digest.update(chunk)
                h.update(f"{f.path}\x00{digest.hexdigest()}\n".encode())
        except (RepositoryError, OSError):
            return None
        return h.hexdigest()

    def revision(self) -> RevisionInfo:
        commit, ref = self._git_head()
        chash = self.content_hash()
        source = "git_head" if commit else ("content_hash" if chash else "unknown")
        return RevisionInfo(commit, ref, chash, source)
