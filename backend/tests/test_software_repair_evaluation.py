from app.software_repair_evaluation import evaluate_repair_change


def test_failed_to_passed_is_improvement_and_requires_review():
    before = {"status": "failed", "tests_executed": True, "stdout": "2 failed, 1 passed"}
    after = {"status": "passed", "tests_executed": True, "stdout": "3 passed"}
    patch = {"changes": [{"path": "generated/src/a.py", "before_sha256": "a", "after_sha256": "b"}]}
    result = evaluate_repair_change(before, after, patch)
    assert result["status"] == "improved"
    assert result["regression"] is False
    assert result["test_counts_before"]["failed"] == 2
    assert result["test_counts_after"]["passed"] == 3
    assert result["changed_files"][0]["path"] == "generated/src/a.py"
    assert result["human_review_required"] is True
    assert result["promotion_allowed"] is False


def test_passed_to_failed_marks_regression():
    result = evaluate_repair_change(
        {"status": "passed", "tests_executed": True},
        {"status": "failed", "tests_executed": True},
    )
    assert result["status"] == "regressed"
    assert result["regression"] is True


def test_missing_execution_evidence_is_unverified():
    result = evaluate_repair_change(
        {"status": "failed", "tests_executed": False},
        {"status": "passed", "tests_executed": True},
    )
    assert result["status"] == "unverified"
    assert result["comparable"] is False
