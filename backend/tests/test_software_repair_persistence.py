import pytest
from app.software_repair_persistence import cycle_result_to_repair_records


def test_converts_attempts_without_workspace_paths_or_logs():
    result = {"attempts": [{"attempt": 1, "workspace_path": "/secret/path",
        "test_report": {"stdout": "sensitive output"},
        "comparison": {"status": "improved", "before_fingerprint": "a" * 64,
        "after_fingerprint": "b" * 64, "reason": "tests_passed", "comparable": True,
        "regression": False, "test_counts_before": {"failed": 1}, "test_counts_after": {"passed": 4}}}]}
    rows = cycle_result_to_repair_records(result, run_id="factory-run-7")
    assert len(rows) == 1
    assert rows[0]["outcome"] == "improved"
    assert rows[0]["run_id"] == "factory-run-7"
    assert "/secret/path" not in repr(rows)
    assert "sensitive output" not in repr(rows)
    assert rows[0]["evidence"]["promotion_allowed"] is False


def test_unknown_or_missing_comparison_is_unverified():
    rows = cycle_result_to_repair_records({"attempts": [{"attempt": 1}, {"attempt": 2,
        "comparison": {"status": "unexpected"}}]}, run_id="r1")
    assert [row["outcome"] for row in rows] == ["unverified", "unverified"]


def test_validates_run_id_and_attempts_shape():
    with pytest.raises(ValueError):
        cycle_result_to_repair_records({"attempts": []}, run_id=" ")
    with pytest.raises(ValueError):
        cycle_result_to_repair_records({"attempts": {}}, run_id="r1")
