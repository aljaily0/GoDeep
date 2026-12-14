from app.software_acceptance import evaluate_acceptance


def test_acceptance_requires_executed_passing_tests():
    assert evaluate_acceptance({"status": "passed", "tests_executed": True}) == {
        "status": "accepted", "accepted": True, "reason": "required_tests_passed"
    }
    assert evaluate_acceptance({"status": "passed", "tests_executed": False})["status"] == "unverified"


def test_failed_or_blocked_tests_never_accept_output():
    failed = evaluate_acceptance({"status": "failed", "tests_executed": True})
    assert failed["status"] == "rejected" and not failed["accepted"]
    blocked = evaluate_acceptance({"status": "blocked", "tests_executed": False})
    assert blocked["status"] == "unverified" and not blocked["accepted"]
    assert evaluate_acceptance(None)["accepted"] is False
