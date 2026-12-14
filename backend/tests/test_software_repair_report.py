from app.software_repair_report import build_repair_cycle_report


def test_report_summarizes_attempts_without_raw_output_or_workspace_paths():
    result = {
        "status": "accepted_pending_review", "accepted": True,
        "stop_reason": "tests_passed_human_review_required", "source_modified": False, "deployed": False,
        "attempts": [{
            "attempt": 1, "workspace_path": "/private/workspace/secret", "test_report": {"stdout": "secret output"},
            "comparison": {
                "status": "improved", "regression": False,
                "before_fingerprint": "a" * 64, "after_fingerprint": "b" * 64,
                "test_counts_before": {"failed": 2, "passed": 3}, "test_counts_after": {"passed": 5},
                "changed_files": [{"path": "generated/src/app.py", "before_sha256": "c" * 64, "after_sha256": "d" * 64}],
            },
            "acceptance": {"accepted": True},
        }],
        "final_comparison": {"status": "improved", "before_fingerprint": "a" * 64, "after_fingerprint": "b" * 64},
    }
    report = build_repair_cycle_report(result)
    assert report["status"] == "accepted_pending_review"
    assert report["attempt_count"] == 1
    assert report["attempts"][0]["test_counts_before"] == {"passed": 3, "failed": 2}
    assert report["attempts"][0]["changed_files"][0]["path"] == "generated/src/app.py"
    assert "workspace_path" not in str(report)
    assert "secret output" not in str(report)
    assert report["human_review_required"] is True
    assert report["promotion_allowed"] is False


def test_report_sanitizes_unknown_status_and_bad_counts():
    report = build_repair_cycle_report({
        "status": "anything", "attempts": [{"attempt": True, "comparison": {
            "status": "success-ish", "test_counts_after": {"passed": -1, "failed": True}
        }}]
    })
    assert report["status"] == "unverified"
    assert report["attempts"][0]["attempt"] is None
    assert report["attempts"][0]["comparison_status"] == "unverified"
    assert report["attempts"][0]["test_counts_after"] is None


def test_report_limits_attempts_and_changed_files():
    cycle = {"status": "attempt_limit_reached", "attempts": [
        {"attempt": i, "comparison": {"status": "unverified", "changed_files": [
            {"path": f"file-{j}.py"} for j in range(250)
        ]}} for i in range(7)
    ]}
    report = build_repair_cycle_report(cycle)
    assert report["attempt_count"] == 5
    assert len(report["attempts"][0]["changed_files"]) == 200
