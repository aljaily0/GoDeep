import json
from types import SimpleNamespace
from app.software_quality_metrics import summarize_runs


def run(status, report=None):
    result = {} if report is None else {"test_result": report}
    return SimpleNamespace(status=status, result_json=json.dumps(result))


def test_quality_pass_requires_executed_passing_tests():
    summary = summarize_runs([
        run("completed", {"status": "passed", "tests_executed": True}),
        run("completed", {"status": "passed", "tests_executed": False}),
        run("failed", {"status": "failed", "tests_executed": True}),
        run("completed"),
    ])
    assert summary["runs_total"] == 4
    assert summary["quality_passed_runs"] == 1
    assert summary["quality_failed_runs"] == 1
    assert summary["quality_unverified_runs"] == 2
    assert summary["tests_executed_runs"] == 2
    assert summary["quality_pass_rate_percent"] == 25.0


def test_empty_project_metrics_are_well_defined():
    summary = summarize_runs([])
    assert summary["runs_total"] == 0
    assert summary["quality_pass_rate_percent"] is None
