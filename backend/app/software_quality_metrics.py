"""Evidence-based quality metrics for Software Factory runs.

A generated/completed run is not automatically a quality-passed run: passing
requires a persisted test report with status=passed and tests_executed=true.
"""
from __future__ import annotations
import json
from collections import Counter
from typing import Iterable, Any


def _result(run: Any) -> dict:
    try:
        value = json.loads(getattr(run, "result_json", "{}") or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def summarize_runs(runs: Iterable[Any]) -> dict:
    rows = list(runs)
    statuses = Counter(str(getattr(run, "status", "unknown")) for run in rows)
    test_statuses: Counter[str] = Counter()
    tested = 0
    quality_passed = 0
    quality_failed = 0
    quality_unverified = 0
    for run in rows:
        report = _result(run).get("test_result")
        if not isinstance(report, dict):
            quality_unverified += 1
            test_statuses["not_available"] += 1
            continue
        status = str(report.get("status", "unknown"))
        test_statuses[status] += 1
        did_execute = report.get("tests_executed") is True
        if did_execute:
            tested += 1
        if status == "passed" and did_execute:
            quality_passed += 1
        elif status in {"failed", "error", "blocked"}:
            quality_failed += 1
        else:
            quality_unverified += 1
    return {
        "runs_total": len(rows),
        "run_statuses": dict(sorted(statuses.items())),
        "test_statuses": dict(sorted(test_statuses.items())),
        "tests_executed_runs": tested,
        "quality_passed_runs": quality_passed,
        "quality_failed_runs": quality_failed,
        "quality_unverified_runs": quality_unverified,
        "quality_pass_rate_percent": round(100 * quality_passed / len(rows), 2) if rows else None,
        "quality_policy": "passed requires persisted test_result.status=passed and tests_executed=true",
    }
