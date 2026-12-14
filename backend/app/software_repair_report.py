"""Build a compact, privacy-conscious report for a bounded repair cycle."""
from __future__ import annotations

from typing import Any, Mapping

_ALLOWED_STATUSES = {
    "accepted", "accepted_pending_review", "repair_stopped", "repair_provider_stopped",
    "unverified", "attempt_limit_reached", "failed", "error", "timed_out", "blocked",
}


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _safe_counts(value: Any) -> dict[str, int] | None:
    if not isinstance(value, Mapping):
        return None
    keys = ("passed", "failed", "errors", "skipped", "xfailed", "xpassed")
    result: dict[str, int] = {}
    for key in keys:
        number = _safe_int(value.get(key))
        if number is not None:
            result[key] = number
    return result or None


def _safe_changed_files(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result = []
    for item in value[:200]:
        if not isinstance(item, Mapping):
            continue
        path = item.get("path")
        if not isinstance(path, str) or not path or len(path) > 500:
            continue
        # Paths are the only human-readable patch details retained; raw content is never copied.
        result.append({
            "path": path.replace("\\", "/"),
            "before_sha256": item.get("before_sha256") if isinstance(item.get("before_sha256"), str) and len(item["before_sha256"]) == 64 else None,
            "after_sha256": item.get("after_sha256") if isinstance(item.get("after_sha256"), str) and len(item["after_sha256"]) == 64 else None,
        })
    return result


def build_repair_cycle_report(cycle_result: Any, *, budget: Any = None) -> dict[str, Any]:
    """Create a serializable summary without copying stdout/stderr, patches, or workspace paths."""
    if not isinstance(cycle_result, Mapping):
        raise TypeError("cycle_result must be a mapping")

    raw_status = cycle_result.get("status")
    status = raw_status if isinstance(raw_status, str) and raw_status in _ALLOWED_STATUSES else "unverified"
    attempts_in = cycle_result.get("attempts")
    attempts_in = attempts_in if isinstance(attempts_in, list) else []
    attempts = []
    for item in attempts_in[:5]:
        if not isinstance(item, Mapping):
            continue
        comparison = item.get("comparison") if isinstance(item.get("comparison"), Mapping) else {}
        acceptance = item.get("acceptance") if isinstance(item.get("acceptance"), Mapping) else {}
        attempts.append({
            "attempt": _safe_int(item.get("attempt")),
            "status": item.get("status") if isinstance(item.get("status"), str) else None,
            "comparison_status": comparison.get("status") if comparison.get("status") in {"improved", "still_passing", "not_fixed", "regressed", "unverified"} else "unverified",
            "regression": comparison.get("regression") if isinstance(comparison.get("regression"), bool) else None,
            "before_fingerprint": comparison.get("before_fingerprint") if isinstance(comparison.get("before_fingerprint"), str) else None,
            "after_fingerprint": comparison.get("after_fingerprint") if isinstance(comparison.get("after_fingerprint"), str) else None,
            "test_counts_before": _safe_counts(comparison.get("test_counts_before")),
            "test_counts_after": _safe_counts(comparison.get("test_counts_after")),
            "changed_files": _safe_changed_files(comparison.get("changed_files")),
            "accepted_by_tests": acceptance.get("accepted") is True,
        })

    final_comparison = cycle_result.get("final_comparison")
    if not isinstance(final_comparison, Mapping) and attempts_in and isinstance(attempts_in[-1], Mapping):
        candidate = attempts_in[-1].get("comparison")
        final_comparison = candidate if isinstance(candidate, Mapping) else {}
    if not isinstance(final_comparison, Mapping):
        final_comparison = {}

    budget_report = None
    if budget is not None:
        ledger = getattr(budget, "ledger", None)
        budget_report = {
            "calls": _safe_int(getattr(budget, "calls", None)),
            "max_calls": _safe_int(getattr(budget, "max_calls", None)),
            "budget_usd": getattr(budget, "budget_usd", None) if isinstance(getattr(budget, "budget_usd", None), (int, float)) else None,
            "estimated_cost_usd": getattr(budget, "estimated_cost_usd", None) if isinstance(getattr(budget, "estimated_cost_usd", None), (int, float)) else None,
            "ledger_entries": len(ledger) if isinstance(ledger, list) else 0,
        }

    return {
        "schema_version": 1,
        "status": status,
        "accepted": cycle_result.get("accepted") is True,
        "stop_reason": cycle_result.get("stop_reason") if isinstance(cycle_result.get("stop_reason"), str) else None,
        "attempt_count": len(attempts),
        "attempts": attempts,
        "final_comparison_status": final_comparison.get("status") if final_comparison.get("status") in {"improved", "still_passing", "not_fixed", "regressed", "unverified"} else "unverified",
        "final_before_fingerprint": final_comparison.get("before_fingerprint") if isinstance(final_comparison.get("before_fingerprint"), str) else None,
        "final_after_fingerprint": final_comparison.get("after_fingerprint") if isinstance(final_comparison.get("after_fingerprint"), str) else None,
        "source_modified": cycle_result.get("source_modified") is True,
        "deployed": cycle_result.get("deployed") is True,
        "human_review_required": True,
        "promotion_allowed": False,
        "budget": budget_report,
    }
