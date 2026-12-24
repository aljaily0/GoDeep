"""Plan -> patch scope. The scope is derived from the APPROVED plan, never from model output."""
from __future__ import annotations

import posixpath
from typing import Any, Iterable

from aurora.swe_contract import PatchScope
from aurora.swe_localize import is_test_path
from aurora.swe_patch import UnsafePath, safe_relpath
from aurora.swe_verifiers import is_dependency_path

MAX_PLANNED_FILES = 50
_GLOB_CHARS = frozenset("*?[]")


class PlanScopeError(ValueError):
    """The plan cannot yield a usable scope (stable code in ``.code``)."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}"[:300])
        self.code = code


def _planned(plan_doc: dict) -> list[tuple[str, str]]:
    """[(path, change_type)] from proposed_changes, normalised, deduplicated, order kept."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in (plan_doc or {}).get("proposed_changes", []) or []:
        ctype = str(item.get("change_type", ""))
        for raw in item.get("paths", []) or []:
            try:
                p = safe_relpath(raw)
            except UnsafePath as exc:
                raise PlanScopeError("scope_invalid", f"unsafe planned path: {str(raw)[:80]!r}") from exc
            if _GLOB_CHARS & set(p):
                raise PlanScopeError("scope_invalid", "planned paths must be exact (no glob characters)")
            if p not in seen:
                seen.add(p)
                out.append((p, ctype))
    return out


def _test_candidates(path: str) -> list[str]:
    if is_test_path(path) or not path.endswith(".py"):
        return []
    d, name = posixpath.split(path)
    stem = name[:-3]
    j = posixpath.join
    return [j(d, f"test_{stem}.py"), j(d, f"{stem}_test.py"), j(d, "tests", f"test_{stem}.py"),
            j("tests", f"test_{stem}.py"), j("test", f"test_{stem}.py")]


def scope_from_plan(plan_doc: dict) -> PatchScope:
    planned = _planned(plan_doc)
    if not planned:
        raise PlanScopeError("scope_empty", "the plan lists no paths to change")
    if len(planned) > MAX_PLANNED_FILES:
        raise PlanScopeError("scope_too_large", f"more than {MAX_PLANNED_FILES} planned paths")
    allowed = [p for p, _ in planned]
    has_test_change = any(t == "test" for _, t in planned)
    if has_test_change:       # exact, derived test-file names of planned sources (still no globs)
        for p, t in planned:
            for cand in _test_candidates(p):
                if cand not in allowed:
                    allowed.append(cand)
    estimate = ((plan_doc.get("resource_estimate") or {}).get("estimated_files_changed", 0)
                if isinstance(plan_doc.get("resource_estimate"), dict) else 0)
    estimate = estimate if isinstance(estimate, int) and not isinstance(estimate, bool) else 0
    max_files = max(1, min(MAX_PLANNED_FILES, max(estimate, len(planned))))
    deps_ok = any(t == "config" and is_dependency_path(p) for p, t in planned)
    return PatchScope(allowed_paths=tuple(allowed), allow_test_changes=has_test_change,
                      allow_dependency_changes=deps_ok, max_files=max_files,
                      max_changed_lines=min(20_000, max(400, 150 * max_files)), max_diff_bytes=400_000)


def plan_coverage(plan_doc: dict, changed_paths: Iterable[str]) -> list[dict[str, Any]]:
    """Findings: a change outside the plan's scope is an error (``scope_violation``); a planned, non-delete path that
    the patch did not touch is a warning (``plan_step_not_covered``)."""
    scope = scope_from_plan(plan_doc)
    allowed = set(scope.allowed_paths)
    changed = sorted(set(changed_paths))
    findings: list[dict[str, Any]] = []
    for p in changed:
        if p not in allowed:
            findings.append({"code": "scope_violation", "severity": "error", "path": p,
                             "message": "path is not part of the approved plan"})
    for p, ctype in _planned(plan_doc):
        if ctype != "delete" and p not in changed:
            findings.append({"code": "plan_step_not_covered", "severity": "warning", "path": p,
                             "message": "planned path was not changed by the patch"})
    return findings
