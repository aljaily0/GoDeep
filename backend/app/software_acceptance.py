"""Evidence-based acceptance gate for Software Factory output."""
from __future__ import annotations
from typing import Any


def evaluate_acceptance(test_report: Any) -> dict[str, Any]:
    """Return a stable acceptance decision; generation completion is not acceptance."""
    if not isinstance(test_report, dict):
        return {"status": "unverified", "accepted": False, "reason": "test_report_missing"}
    status = test_report.get("status")
    executed = test_report.get("tests_executed") is True
    if status == "passed" and executed:
        return {"status": "accepted", "accepted": True, "reason": "required_tests_passed"}
    if executed and status in {"failed", "error", "timed_out"}:
        return {"status": "rejected", "accepted": False, "reason": f"tests_{status}"}
    if status == "blocked":
        return {"status": "unverified", "accepted": False, "reason": "test_execution_blocked"}
    if status == "skipped" or not executed:
        return {"status": "unverified", "accepted": False, "reason": "tests_not_executed"}
    return {"status": "unverified", "accepted": False, "reason": "test_evidence_incomplete"}
