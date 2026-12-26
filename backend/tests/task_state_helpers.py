"""Fixture helpers for tests that need a task in a given state (AURORA Phase 1).

`tasks.status` is derived from `tasks.journey_state` and only app.task_lifecycle may change either (a before_flush guard
rejects direct writes, a CHECK ties the pair together). Production code therefore moves tasks through
`task_lifecycle.transition()`; FIXTURES that just need "an approved task" set BOTH columns with a Core UPDATE, which is
invisible to the guard and satisfies the CHECK. No task_events row is written for such a forced state.
"""
from sqlalchemy import update

from app.models import Task
from app.task_lifecycle import LEGACY_TO_JOURNEY


def force_task_state(db, task_id: int, status: str) -> None:
    """Set status AND journey_state of an existing task (fixture shortcut; flushes, does not commit)."""
    db.flush()
    db.execute(update(Task).where(Task.id == task_id)
               .values(status=status, journey_state=LEGACY_TO_JOURNEY[status]).execution_options(synchronize_session=False))
    task = db.get(Task, task_id)
    if task is not None:
        db.refresh(task)


def make_task(db, *, company_id: int, title: str = "t", status: str = "pending", **fields) -> Task:
    """Insert a task in the initial state, then force `status` (see module docstring). Flushed, not committed."""
    task = Task(company_id=company_id, title=title, **fields)
    db.add(task)
    db.flush()
    if status != "pending":
        force_task_state(db, task.id, status)
    return task
