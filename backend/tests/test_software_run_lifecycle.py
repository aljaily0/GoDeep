import pytest
from types import SimpleNamespace

from app.software_run_lifecycle import ALLOWED_TRANSITIONS, transition_run, validate_run_transition


def test_expected_software_run_lifecycle_is_explicit():
    assert "approved_waiting_for_worker" in ALLOWED_TRANSITIONS["awaiting_approval"]
    assert "running" in ALLOWED_TRANSITIONS["approved_waiting_for_worker"]
    assert "completed" in ALLOWED_TRANSITIONS["running"]
    assert ALLOWED_TRANSITIONS["completed"] == frozenset()


@pytest.mark.parametrize("current,target", [
    ("awaiting_approval", "completed"),
    ("completed", "running"),
    ("failed", "completed"),
    ("rejected", "approved_waiting_for_worker"),
    ("unknown", "running"),
])
def test_invalid_software_run_transitions_are_rejected(current, target):
    with pytest.raises(ValueError):
        validate_run_transition(current, target)


def test_transition_run_updates_only_after_validation():
    run = SimpleNamespace(status="running")
    transition_run(run, "completed")
    assert run.status == "completed"
    with pytest.raises(ValueError):
        transition_run(run, "running")
    assert run.status == "completed"
