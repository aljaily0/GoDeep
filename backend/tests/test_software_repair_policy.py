import pytest
from app.software_repair_policy import plan_repair


def test_failed_tests_schedule_bounded_repair():
    result = plan_repair({"status": "failed", "tests_executed": True, "reason": "assertion"}, attempt=0, max_attempts=2)
    assert result["action"] == "repair"
    assert result["attempt"] == 1
    assert result["requires_retest"] is True
    assert result["requires_human_approval_before_release"] is True


def test_passed_tests_are_accepted_without_repair():
    assert plan_repair({"status": "passed", "tests_executed": True})["action"] == "accept"


@pytest.mark.parametrize("report", [None, {"status": "blocked", "tests_executed": False}, {"status": "skipped", "tests_executed": False}])
def test_missing_or_blocked_test_evidence_does_not_trigger_repair(report):
    assert plan_repair(report)["action"] == "stop"


def test_attempt_limit_stops_loop():
    result = plan_repair({"status": "failed", "tests_executed": True}, attempt=2, max_attempts=2)
    assert result["action"] == "stop"
    assert result["reason"] == "repair_attempt_limit_reached"


def test_attempt_limit_is_capped():
    with pytest.raises(ValueError):
        plan_repair({"status": "failed", "tests_executed": True}, max_attempts=6)
