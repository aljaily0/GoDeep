from app.software_repair_policy import plan_repair


def test_worker_repair_contract_is_bounded_and_requires_isolation():
    result = plan_repair({"status": "failed", "tests_executed": True, "reason": "assertion failed"}, attempt=0, max_attempts=2)
    assert result["action"] == "repair"
    assert result["attempt"] == 1
    assert result["requires_isolated_worker"] is True
    assert result["requires_retest"] is True
    assert result["requires_human_approval_before_release"] is True


def test_no_repair_when_test_execution_is_blocked():
    result = plan_repair({"status": "blocked", "tests_executed": False}, attempt=0, max_attempts=2)
    assert result["action"] == "stop"
    assert result["reason"] == "tests_not_executed"


def test_repair_stops_at_limit():
    result = plan_repair({"status": "failed", "tests_executed": True}, attempt=2, max_attempts=2)
    assert result["action"] == "stop"
    assert result["reason"] == "repair_attempt_limit_reached"
