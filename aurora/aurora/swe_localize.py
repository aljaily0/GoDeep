"""Deterministic fault localization (Agentless-style step 1; ADR-0009).

Input is failing-test / traceback text, which is UNTRUSTED. The localizer is a pure function
that only *extracts path-shaped tokens* and keeps those that name an existing regular file inside
the snapshot. It never follows instructions in the text, never selects tools, and its output is
data (candidate file names), not authority.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from .swe_contract import LocalizationResult
from .swe_patch import UnsafePath, safe_relpath

_SUFFIXES = r"py|pyi|js|jsx|ts|tsx|go|rs|java|kt|c|h|cc|cpp|hpp|cs|rb|php|swift"
_PATHLIKE = re.compile(rf"""(?<![\w./\\:-])((?:[A-Za-z]:)?[\w./\\\-]*[\w\-]\.(?:{_SUFFIXES}))(?![\w])""")
MAX_CANDIDATES = 10
_TEST_RE = re.compile(r"(^|/)(tests?|__tests__)/|(^|/)test_[^/]*$|_test\.[^/.]+$|(^|/)conftest\.py$",
                      re.IGNORECASE)


def is_test_path(rel: str) -> bool:
    return bool(_TEST_RE.search(rel.replace("\\", "/")))


def _to_relative(token: str, base: Path) -> str | None:
    t = token.replace("\\", "/")
    if re.match(r"^[A-Za-z]:", t) or t.startswith("/"):
        # absolute: accept only if it lies under the snapshot root
        try:
            rel = os.path.relpath(os.path.realpath(t), os.path.realpath(base))
        except ValueError:
            return None
        t = rel.replace("\\", "/")
    try:
        return safe_relpath(t)
    except UnsafePath:
        return None


def localize(failure_output: str, base_dir: str | Path) -> LocalizationResult:
    """Candidate files named by ``failure_output`` that exist (as regular, non-symlink files)
    inside ``base_dir``, in order of first appearance; sources are listed apart from tests."""
    base = Path(base_dir)
    root = Path(os.path.realpath(base))
    suspects: list[str] = []
    tests: list[str] = []
    dropped = 0
    seen: set[str] = set()
    for m in _PATHLIKE.finditer(failure_output or ""):
        token = m.group(1)
        rel = _to_relative(token, base)
        if rel is None:
            dropped += 1
            continue
        if rel in seen:
            continue
        seen.add(rel)
        p = base / rel
        try:
            ok = p.is_file() and not p.is_symlink() \
                and Path(os.path.realpath(p)).relative_to(root) is not None
        except ValueError:
            ok = False
        if not ok:
            dropped += 1
            continue
        (tests if is_test_path(rel) else suspects).append(rel)
        if len(suspects) + len(tests) >= MAX_CANDIDATES:
            break
    return LocalizationResult(suspect_files=tuple(suspects), test_files=tuple(tests),
                              dropped_references=dropped)
