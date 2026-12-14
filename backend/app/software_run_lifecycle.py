"""Explicit lifecycle rules for auditable Software Factory runs.

This module validates state changes only; it does not execute code or provide
persistence/locking. Database conditional updates remain necessary for claims.
"""
from __future__ import annotations

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "awaiting_approval": frozenset({"approved_waiting_for_worker", "rejected"}),
    "approved_waiting_for_worker": frozenset({"running"}),
    "running": frozenset({"completed", "failed", "approved_waiting_for_worker"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "rejected": frozenset(),
}


def validate_run_transition(current: str, target: str) -> None:
    """Raise ValueError unless target is a documented transition from current."""
    if current not in ALLOWED_TRANSITIONS:
        raise ValueError(f"Unknown software run status: {current}")
    if target not in ALLOWED_TRANSITIONS[current]:
        raise ValueError(f"Invalid software run transition: {current} -> {target}")


def transition_run(run, target: str) -> None:
    """Validate and apply a status change to a run-like object."""
    validate_run_transition(run.status, target)
    run.status = target


def record_run_event(db, run, event_type: str, *, actor_user_id=None, from_status=None, to_status=None, details=None) -> None:
    """Append a timeline event in the caller's transaction."""
    import json
    from app.models import SoftwareTaskRunEvent
    db.add(SoftwareTaskRunEvent(
        company_id=run.company_id, project_id=run.project_id, run_id=run.id,
        actor_user_id=actor_user_id, event_type=event_type,
        from_status=from_status, to_status=to_status,
        details_json=json.dumps(details or {}, ensure_ascii=False, default=str),
    ))
