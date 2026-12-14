"""Deterministic repository primitives for the Software Engineering Center (ADR-0009).

Pure standard library, no git binary, no network, never executes repository code:
  * ``tree_digest`` / ``snapshot_tree``: content digest of a work tree and a safe copy of it
  * ``safe_relpath``: strict relative-path validation (no escape, no absolute/drive/ADS paths)
  * ``parse_unified_diff`` / ``apply_diff``: strict unified-diff parser and zero-fuzz applier
    (renames, copies, mode changes, symlinks and binary patches are REFUSED, not approximated)
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

EXCLUDED_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".venv", "node_modules",
                           ".mypy_cache", ".ruff_cache"})
MAX_FILES = 5000
MAX_FILE_BYTES = 2_000_000
MAX_TOTAL_BYTES = 100_000_000


class PatchError(ValueError):
    """The diff is malformed, unsupported or does not apply."""


class UnsafePath(PatchError):
    pass


class SnapshotError(ValueError):
    pass


# ------------------------------------------------------------------ paths
def safe_relpath(raw: str) -> str:
    """Normalise a repo-relative path or raise ``UnsafePath``. Rejects empty, absolute,
    drive/ADS (``:``), backslash, NUL, ``.``/``..`` segments, trailing dot/space segments."""
    if not isinstance(raw, str) or not raw:
        raise UnsafePath("empty path")
    if "\x00" in raw or "\\" in raw or ":" in raw or raw.startswith(("/", "~")):
        raise UnsafePath(f"unsafe path: {raw!r}")
    parts = raw.split("/")
    for p in parts:
        if p in ("", ".", "..") or p != p.rstrip(" .") or any(ord(c) < 32 for c in p):
            raise UnsafePath(f"unsafe path segment in {raw!r}")
    return "/".join(parts)


def resolve_inside(root: Path, rel: str) -> Path:
    """Join ``rel`` under ``root`` and prove the real path stays inside (symlink-safe)."""
    rel = safe_relpath(rel)
    base = Path(os.path.realpath(root))
    target = Path(os.path.realpath(base / rel))
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise UnsafePath(f"path escapes root: {rel!r}") from exc
    return target


# ------------------------------------------------------------------ tree digest / snapshot
def _walk(root: Path):
    """Yield (relpath, abspath) of every regular file, sorted; refuses symlinks."""
    count = total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
        for d in dirnames:
            if os.path.islink(os.path.join(dirpath, d)):
                raise SnapshotError(f"symlink not allowed: {d}")
        for f in sorted(filenames):
            p = Path(dirpath) / f
            if p.is_symlink():
                raise SnapshotError(f"symlink not allowed: {f}")
            size = p.stat().st_size
            count += 1
            total += size
            if count > MAX_FILES or size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
                raise SnapshotError("repository exceeds snapshot limits")
            yield p.relative_to(root).as_posix(), p


def tree_digest(root: str | Path) -> str:
    """sha256 over sorted (relpath, file sha256) pairs. Content-only: no mtimes or modes."""
    root = Path(root)
    if not root.is_dir():
        raise SnapshotError("not a directory")
    h = hashlib.sha256()
    for rel, p in _walk(root):
        h.update(rel.encode("utf-8") + b"\x00" + hashlib.sha256(p.read_bytes()).digest() + b"\n")
    return "sha256:" + h.hexdigest()


def snapshot_tree(src: str | Path, dst: str | Path) -> str:
    """Copy ``src`` to a fresh ``dst`` (must not exist) and return its tree digest."""
    src, dst = Path(src), Path(dst)
    if dst.exists():
        raise SnapshotError("destination already exists")
    files = list(_walk(src))
    dst.mkdir(parents=True)
    for rel, p in files:
        out = dst / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, out)
    return tree_digest(dst)


# ------------------------------------------------------------------ diff parsing
@dataclass
class Hunk:
    old_start: int
    old_len: int
    new_start: int
    new_len: int
    lines: list[tuple[str, str]] = field(default_factory=list)   # (' ' | '+' | '-', text)
    no_newline_after_new: bool = False


@dataclass
class FilePatch:
    path: str                 # normalised relative path
    is_new: bool = False
    is_delete: bool = False
    hunks: list[Hunk] = field(default_factory=list)

    @property
    def added(self) -> int:
        return sum(1 for h in self.hunks for t, _ in h.lines if t == "+")

    @property
    def removed(self) -> int:
        return sum(1 for h in self.hunks for t, _ in h.lines if t == "-")


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_REFUSED_PREFIXES = ("rename from", "rename to", "copy from", "copy to", "similarity index",
                     "dissimilarity index", "old mode", "new mode", "Binary files",
                     "GIT binary patch", "deleted file mode 120", "new file mode 120")


def _strip_prefix(token: str) -> str | None:
    token = token.split("\t")[0].strip()
    if token == "/dev/null":
        return None
    if token.startswith(("a/", "b/")):
        token = token[2:]
    return safe_relpath(token)


def parse_unified_diff(diff: str) -> list[FilePatch]:
    """Parse a (git-style or plain) unified diff. Raises ``PatchError`` on anything it does not
    fully understand."""
    if "\x00" in diff:
        raise PatchError("NUL byte in diff")
    lines = diff.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    out: list[FilePatch] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if line.startswith(_REFUSED_PREFIXES):
            raise PatchError(f"unsupported diff feature: {line.split(' ')[0]} ...")
        if line.startswith("--- "):
            if i + 1 >= n or not lines[i + 1].startswith("+++ "):
                raise PatchError("'---' not followed by '+++'")
            old, new = _strip_prefix(line[4:]), _strip_prefix(lines[i + 1][4:])
            if old is None and new is None:
                raise PatchError("both sides are /dev/null")
            if old is not None and new is not None and old != new:
                raise PatchError("renames are not supported")
            fp = FilePatch(path=new or old or "", is_new=old is None, is_delete=new is None)
            if any(f.path == fp.path for f in out):
                raise PatchError(f"file patched twice: {fp.path}")
            i += 2
            while i < n and lines[i].startswith("@@"):
                m = _HUNK.match(lines[i])
                if not m:
                    raise PatchError("malformed hunk header")
                h = Hunk(int(m[1]), int(m[2]) if m[2] is not None else 1,
                         int(m[3]), int(m[4]) if m[4] is not None else 1)
                i += 1
                old_seen = new_seen = 0
                while i < n and (old_seen < h.old_len or new_seen < h.new_len
                                 or (i < n and lines[i].startswith("\\"))):
                    body = lines[i]
                    if body.startswith("\\"):
                        if not h.lines:
                            raise PatchError("stray no-newline marker")
                        if h.lines[-1][0] in (" ", "+"):
                            h.no_newline_after_new = True
                        i += 1
                        continue
                    tag, text = (body[:1], body[1:]) if body else (" ", "")
                    if tag not in (" ", "+", "-"):
                        raise PatchError("malformed hunk body")
                    if tag in (" ", "-"):
                        old_seen += 1
                    if tag in (" ", "+"):
                        new_seen += 1
                    h.lines.append((tag, text))
                    i += 1
                if old_seen != h.old_len or new_seen != h.new_len:
                    raise PatchError("hunk line counts do not match header")
                fp.hunks.append(h)
            if not fp.hunks:
                raise PatchError(f"no hunks for {fp.path}")
            out.append(fp)
            continue
        i += 1   # headers (diff --git, index, new file mode, ...) and free text are ignored
    if not out:
        raise PatchError("no file patches found")
    return out


# ------------------------------------------------------------------ applying
def _apply_to_text(original: str | None, fp: FilePatch) -> str | None:
    """Return new content (None = file deleted). Zero fuzz, zero offset."""
    if fp.is_new:
        if original is not None:
            raise PatchError(f"{fp.path}: file already exists")
        src: list[str] = []
        had_nl = True
    else:
        if original is None:
            raise PatchError(f"{fp.path}: file does not exist")
        src = original.split("\n")
        had_nl = src[-1] == ""
        if had_nl:
            src.pop()
    result: list[str] = []
    pos = 0
    final_nl = had_nl
    for h in fp.hunks:
        idx = h.old_start if h.old_len == 0 else h.old_start - 1
        if idx < pos or idx > len(src):
            raise PatchError(f"{fp.path}: hunk out of order or out of range")
        result.extend(src[pos:idx])
        cur = idx
        for tag, text in h.lines:
            if tag in (" ", "-"):
                if cur >= len(src) or src[cur] != text:
                    raise PatchError(f"{fp.path}: context mismatch near line {cur + 1}")
                if tag == " ":
                    result.append(text)
                cur += 1
            else:
                result.append(text)
        pos = cur
        if pos >= len(src):          # hunk reaches end of file: its marker decides the final newline
            final_nl = not h.no_newline_after_new
    result.extend(src[pos:])
    if fp.is_delete:
        if result:
            raise PatchError(f"{fp.path}: delete patch does not remove all content")
        return None
    if not result:
        return ""
    return "\n".join(result) + ("\n" if final_nl else "")


def apply_diff(root: str | Path, diff: str) -> list[str]:
    """Apply ``diff`` inside ``root`` (a throwaway copy!). All-or-nothing validation first, then
    writes. Returns the touched relative paths. Raises ``PatchError``/``UnsafePath``."""
    root = Path(root)
    patches = parse_unified_diff(diff)
    staged: list[tuple[Path, str | None]] = []
    for fp in patches:
        target = resolve_inside(root, fp.path)
        if (root / fp.path).is_symlink():
            raise UnsafePath(f"symlink in path: {fp.path}")
        original = None
        if target.exists():
            if not target.is_file():
                raise PatchError(f"{fp.path}: not a regular file")
            try:
                original = target.read_bytes().decode("utf-8")
            except UnicodeDecodeError as exc:
                raise PatchError(f"{fp.path}: not valid UTF-8 text") from exc
        staged.append((target, _apply_to_text(original, fp)))
    for target, content in staged:
        if content is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode("utf-8"))
    return [fp.path for fp in patches]


def diff_paths(diff: str) -> tuple[str, ...]:
    """Real touched paths derived from the diff (sorted), independent of any worker claim."""
    return tuple(sorted(fp.path for fp in parse_unified_diff(diff)))
