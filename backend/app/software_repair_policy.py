"""Bounded, evidence-driven repair-loop policy for Software Factory runs.

This module plans repair attempts; it does not modify or execute generated code.
Actual repair must be performed by an approved, isolated worker and re-tested.
"""
from __future__ import annotations
from typing import Any

DEFAULT_MAX_ATTEMPTS = 2
MAX_ALLOWED_ATTEMPTS = 5


def plan_repair(test_report: Any, *, attempt: int = 0, max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> dict[str, Any]:
    """Decide whether a failed test report warrants another bounded repair attempt."""
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 0:
        raise ValueError("attempt must be a non-negative integer")
    if not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or not 0 <= max_attempts <= MAX_ALLOWED_ATTEMPTS:
        raise ValueError(f"max_attempts must be between 0 and {MAX_ALLOWED_ATTEMPTS}")
    if not isinstance(test_report, dict):
        return {"action": "stop", "reason": "test_report_missing", "attempt": attempt, "max_attempts": max_attempts}
    status = test_report.get("status")
    executed = test_report.get("tests_executed") is True
    if status == "passed" and executed:
        return {"action": "accept", "reason": "tests_passed", "attempt": attempt, "max_attempts": max_attempts}
    if not executed or status in {"blocked", "skipped"}:
        return {"action": "stop", "reason": "tests_not_executed", "attempt": attempt, "max_attempts": max_attempts}
    if status not in {"failed", "error", "timed_out"}:
        return {"action": "stop", "reason": "test_evidence_incomplete", "attempt": attempt, "max_attempts": max_attempts}
    if attempt >= max_attempts:
        return {"action": "stop", "reason": "repair_attempt_limit_reached", "attempt": attempt, "max_attempts": max_attempts}
    return {
        "action": "repair",
        "reason": f"tests_{status}",
        "attempt": attempt + 1,
        "max_attempts": max_attempts,
        "failure_summary": str(test_report.get("reason") or test_report.get("summary") or status)[:1000],
        "requires_isolated_worker": True,
        "requires_retest": True,
        "requires_human_approval_before_release": True,
    }
