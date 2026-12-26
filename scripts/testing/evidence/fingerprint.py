"""Fingerprints: file bytes -> SHA-256 (no newline normalisation; CRLF vs LF *is* a change),
glob helpers, and environment facts.

A (path, size, mtime_ns, ctime_ns, inode) cache avoids re-reading unchanged files.  The key is
(size, mtime_ns, ctime_ns, inode); any change forces a re-hash and a missing file hashes to None.
Residual caveat: an edit that restores size, mtime AND ctime (needs privileged tampering) would be
missed, so ``run`` never uses the cache (Hasher(cache=None)); only ``plan``/``status`` may.
"""
from __future__ import annotations

import hashlib
import os
import platform
import re
import sys
from pathlib import Path

from .schema import sha256_obj

SKIP_DIRS = {"node_modules", "__pycache__", ".git", ".venv", ".next", ".pytest_cache", ".aurora-test-data"}


class Hasher:
    def __init__(self, root: Path, cache=None):
        self.root, self.cache, self._mem = Path(root), cache, {}

    def file(self, rel: str):
        """sha256 hex of the file bytes, or None if missing/unreadable."""
        if rel in self._mem:
            return self._mem[rel]
        p = self.root / rel
        try:
            st = p.stat()
            if not p.is_file():
                raise OSError
            key = (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino or 0)
            hit = self.cache.get(rel, *key) if self.cache else None
            if hit is None:
                hit = hashlib.sha256(p.read_bytes()).hexdigest()
                if self.cache:
                    self.cache.put(rel, *key, hit)
        except OSError:
            hit = None
        self._mem[rel] = hit
        return hit

    def files(self, rels) -> dict:
        """{path: sha}; a missing file maps to the literal string 'MISSING' (never a valid hash)."""
        return {r: self.file(r) or "MISSING" for r in sorted(set(rels))}


def glob_to_re(pat: str) -> re.Pattern:
    out, i = "", 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out += "(?:.*/)?"; i += 3
        elif pat.startswith("**", i):
            out += ".*"; i += 2
        elif pat[i] == "*":
            out += "[^/]*"; i += 1
        elif pat[i] == "?":
            out += "[^/]"; i += 1
        else:
            out += re.escape(pat[i]); i += 1
    return re.compile("^" + out + "$")


def glob_match(path: str, patterns) -> bool:
    return any(glob_to_re(p).match(path) for p in patterns)


def expand(root: Path, patterns) -> list:
    """Repo-relative POSIX files matching any glob.  Walks only from each pattern's static prefix and
    prunes vendored/build dirs (node_modules etc.), so huge trees are never traversed."""
    found = set()
    for pat in patterns:
        parts, static = pat.split("/"), []
        for part in parts[:-1]:
            if any(c in part for c in "*?"):
                break
            static.append(part)
        if not any(c in pat for c in "*?"):  # literal path: no traversal at all
            if Path(root, pat).is_file():
                found.add(pat)
            continue
        rx = glob_to_re(pat)
        base = Path(root, *static)
        for dp, dns, fns in os.walk(base):
            dns[:] = [d for d in dns if d not in SKIP_DIRS]
            for fn in fns:
                rel = (Path(dp) / fn).relative_to(root).as_posix()
                if rx.match(rel):
                    found.add(rel)
    return sorted(found)


_DIST_CACHE: dict = {}


def installed_distributions() -> dict:
    if not _DIST_CACHE:
        from importlib import metadata
        for d in metadata.distributions():
            name = (d.metadata["Name"] or "").lower().replace("_", "-")
            if name:
                _DIST_CACHE[name] = d.version
    return dict(_DIST_CACHE)


def env_facts(profile: dict, hasher: Hasher, manifest_env: dict) -> dict:
    """Profile-relevant environment facts.  Env var VALUES are never stored: names listed in
    ``env_presence`` yield a bool; names in ``env_hashed`` yield a sha256 of the value."""
    kind = profile["kind"]
    facts: dict = {"platform": f"{platform.system()}-{platform.release()}"}
    if kind == "pytest":
        facts["python"] = f"{platform.python_implementation()}-{platform.python_version()}"
        facts["distributions"] = installed_distributions()
    else:
        facts["node"] = _node_version()
    for n in profile.get("env_presence", []):
        facts[f"env:{n}"] = bool(os.environ.get(n))
    for n in profile.get("env_hashed", []):
        v = os.environ.get(n)
        facts[f"envhash:{n}"] = sha256_obj(v) if v is not None else None
    facts.update(manifest_env)
    return facts


_NODE: list = []


def _node_version() -> str:
    if not _NODE:
        _NODE.append(_node_version_uncached())
    return _NODE[0]


def _node_version_uncached() -> str:
    import shutil
    import subprocess
    exe = shutil.which("node")
    if not exe:
        return "unavailable"
    try:
        return subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20).stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def env_hash(facts: dict) -> str:
    return sha256_obj(facts)


def diff_facts(old: dict, new: dict) -> list:
    """Human reasons describing which environment facts differ."""
    reasons = []
    for k in sorted(set(old) | set(new)):
        if k == "distributions":
            od, nd = old.get(k) or {}, new.get(k) or {}
            ch = sorted(n for n in set(od) | set(nd) if od.get(n) != nd.get(n))
            if ch:
                reasons.append("installed packages changed: " + ", ".join(f"{n} {od.get(n)}->{nd.get(n)}" for n in ch[:8]) + (" ..." if len(ch) > 8 else ""))
        elif old.get(k) != new.get(k):
            reasons.append(f"environment fact {k}: {old.get(k)!r} -> {new.get(k)!r}")
    return reasons


def python_exe() -> str:
    return sys.executable
