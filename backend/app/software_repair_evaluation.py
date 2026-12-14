"""Evidence-based before/after evaluation for bounded repair attempts."""
from __future__ import annotations
import hashlib
import re
from typing import Any, Mapping

_SUMMARY = re.compile(r"(?P<count>\d+)\s+(?P<kind>passed|failed|error|errors|skipped|xfailed|xpassed)")


def _test_counts(report: Mapping[str, Any]) -> dict[str, int]:
    text = "\n".join(str(report.get(key, "") or "") for key in ("stdout", "stderr"))
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0, "xfailed": 0, "xpassed": 0}
    for match in _SUMMARY.finditer(text):
        kind = match.group("kind")
        if kind == "error":
            kind = "errors"
        counts[kind] = int(match.group("count"))
    return counts


def _report_fingerprint(report: Mapping[str, Any]) -> str:
    # Fingerprint the non-sensitive outcome, not full stdout/stderr that may contain data.
    parts = [str(report.get("status", "unknown")), str(report.get("tests_executed", False)), str(report.get("return_code", ""))]
    parts.extend(f"{key}:{value}" for key, value in sorted(_test_counts(report).items()))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def evaluate_repair_change(before: Any, after: Any, patch_report: Any = None) -> dict[str, Any]:
    """Compare test evidence before/after; passing after repair still requires human review."""
    if not isinstance(before, Mapping) or not isinstance(after, Mapping):
        return {"status": "unverified", "comparable": False, "regression": None,
                "reason": "missing_test_report", "changed_files": [], "test_counts_before": None,
                "test_counts_after": None}
    before_executed = before.get("tests_executed") is True
    after_executed = after.get("tests_executed") is True
    if not before_executed or not after_executed:
        status, reason, regression = "unverified", "both_test_reports_must_confirm_execution", None
    elif after.get("status") == "passed":
        status, reason = "improved" if before.get("status") != "passed" else "still_passing", "post_repair_tests_passed"
        regression = False
    elif before.get("status") == "passed":
        status, reason, regression = "regressed", "tests_passed_before_but_not_after", True
    elif after.get("status") in {"failed", "error", "timed_out"}:
        status, reason, regression = "not_fixed", "post_repair_tests_still_failing", False
    else:
        status, reason, regression = "unverified", "post_repair_result_not_comparable", None
    changed = []
    if isinstance(patch_report, Mapping) and isinstance(patch_report.get("changes"), list):
        for item in patch_report["changes"]:
            if isinstance(item, Mapping) and isinstance(item.get("path"), str):
                changed.append({"path": item["path"], "before_sha256": item.get("before_sha256"),
                                "after_sha256": item.get("after_sha256")})
    return {
        "status": status, "comparable": before_executed and after_executed,
        "regression": regression, "reason": reason,
        "before_status": str(before.get("status", "unknown")),
        "after_status": str(after.get("status", "unknown")),
        "test_counts_before": _test_counts(before) if before_executed else None,
        "test_counts_after": _test_counts(after) if after_executed else None,
        "before_fingerprint": _report_fingerprint(before),
        "after_fingerprint": _report_fingerprint(after),
        "changed_files": changed,
        "human_review_required": True,
        "promotion_allowed": False,
    }
