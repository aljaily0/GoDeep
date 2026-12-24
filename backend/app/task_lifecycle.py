"""Task journey: the ONE place that decides and applies task state changes (AURORA Phase 1).

`tasks.status` keeps its five legacy values (pending/approved/rejected/in_progress/completed) and is DERIVED from the
precise, persisted `tasks.journey_state`. Only this module may change either column:

  * `TRANSITIONS` is the single transition table; API endpoints must not carry their own rules.
  * `transition()` validates, applies the change as an atomic compare-and-set on the stored journey state, appends a
    `task_events` row (next seq per task), a hash-chained audit event and a transactional-outbox event, all in the
    CALLER's transaction (it never commits). Any failure raises, so the caller's rollback leaves no partial event.
  * `reopen()` is the explicit governed way back from REJECTED/FAILED/CANCELLED/EXPIRED; no ordinary edit reopens a task.
  * `record_created()` writes the creation event (every task-creating path calls it).
  * A `before_flush` guard (registered on the Session class in app/db.py) raises RuntimeError when code assigns
    `task.status` / `task.journey_state` directly. `GUARD_ENFORCED` is the module-level switch.

Reads of the journey (`latest_plan`) and the plan writer (`save_plan`) live here too; nothing produces plans before Phase 3.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime

from sqlalchemy import func, inspect as sa_inspect, select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from app.enterprise_core import append_audit_event, enqueue_outbox_event
from app.models import ExecutionArtifact, Membership, Task, TaskEvent, TaskPlan, TaskStep, now_utc
from app.problem import ProblemError, get_correlation_id

GUARD_ENFORCED = True        # module-level switch for the before_flush guard (leave True)

CREATED, ANALYZING, PLANNING, AWAITING_APPROVAL, APPROVED = "CREATED", "ANALYZING", "PLANNING", "AWAITING_APPROVAL", "APPROVED"
EXECUTING, VERIFYING, COMPLETED = "EXECUTING", "VERIFYING", "COMPLETED"
REJECTED, FAILED, CANCELLED, EXPIRED = "REJECTED", "FAILED", "CANCELLED", "EXPIRED"
STATES = (CREATED, ANALYZING, PLANNING, AWAITING_APPROVAL, APPROVED, EXECUTING, VERIFYING, COMPLETED,
          REJECTED, FAILED, CANCELLED, EXPIRED)

# The only transition table. Terminal-but-reopenable states are absent here on purpose: see REOPENABLE / reopen().
TRANSITIONS: dict[str, frozenset[str]] = {
    CREATED: frozenset({ANALYZING, PLANNING, AWAITING_APPROVAL, APPROVED, REJECTED, CANCELLED, EXPIRED}),
    ANALYZING: frozenset({PLANNING, AWAITING_APPROVAL, REJECTED, FAILED, CANCELLED}),
    PLANNING: frozenset({AWAITING_APPROVAL, REJECTED, FAILED, CANCELLED}),
    AWAITING_APPROVAL: frozenset({APPROVED, REJECTED, CANCELLED, EXPIRED, PLANNING}),   # PLANNING = plan revision requested (Phase 3)
    APPROVED: frozenset({EXECUTING, AWAITING_APPROVAL, CANCELLED, EXPIRED, PLANNING}),  # AWAITING_APPROVAL = content changed;
                                                                                        # PLANNING = revision (approval revoked)
    EXECUTING: frozenset({VERIFYING, COMPLETED, FAILED, CANCELLED}),
    VERIFYING: frozenset({COMPLETED, FAILED, EXECUTING, REJECTED, CANCELLED}),  # EXECUTING = remediation; REJECTED/CANCELLED (Phase 4+5)
    COMPLETED: frozenset(),
    REJECTED: frozenset(), FAILED: frozenset(), CANCELLED: frozenset(), EXPIRED: frozenset(),
}
REOPENABLE = frozenset({REJECTED, FAILED, CANCELLED, EXPIRED})     # -> CREATED, only through reopen()

# Engineering tasks (Phase 3; marked by their `engineering.request` artifact) move forward ONLY through the engineering
# workflow's own operations: the plan-bound approval cannot be bypassed by the generic approve/start routes. Stopping
# (reject / fail / cancel / expire) stays available everywhere.
ENGINEERING_REQUEST_KIND = "engineering.request"
ENGINEERING_OPERATIONS = frozenset({"analysis_started", "analysis_failed", "plan_ready", "plan_approved",
                                    "plan_changes_requested",
                                    # Phase 4+5 governed execution (docs/01-architecture/ai-architecture/ENGINEERING_EXECUTION.md)
                                    "execution_started", "verification_started", "execution_failed",
                                    "execution_cancelled", "result_accepted", "result_rejected"})
_ENGINEERING_GUARDED = frozenset({ANALYZING, PLANNING, AWAITING_APPROVAL, APPROVED, EXECUTING, VERIFYING, COMPLETED})

STATUS_FOR: dict[str, str] = {
    CREATED: "pending", ANALYZING: "pending", PLANNING: "pending", AWAITING_APPROVAL: "pending",
    APPROVED: "approved", EXECUTING: "in_progress", VERIFYING: "in_progress", COMPLETED: "completed",
    REJECTED: "rejected", FAILED: "rejected", CANCELLED: "rejected", EXPIRED: "rejected",
}
LEGACY_TO_JOURNEY = {"pending": CREATED, "approved": APPROVED, "rejected": REJECTED,
                     "in_progress": EXECUTING, "completed": COMPLETED}

SELF_REVIEW_DETAIL = "لا يمكنك اعتماد أو رفض مهمة أنشأتها بنفسك إلا إذا كنت المالك الوحيد للشركة"
_OPERATION = re.compile(r"^[a-z][a-z_]{1,38}$")


def derive_status(journey_state: str) -> str:
    return STATUS_FOR[journey_state]


def allowed_targets(journey_state: str, *, include_reopen: bool = False) -> frozenset[str]:
    out = TRANSITIONS.get(journey_state, frozenset())
    return out | {CREATED} if include_reopen and journey_state in REOPENABLE else out


def _dumps(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


# --- governance helpers ------------------------------------------------------------------------------------------
def can_review(db: Session, ctx, task: Task) -> bool:
    """Shared self-review rule (legacy review_task, now also v1 approve/reject): the creator of a task may not approve or
    reject it, except the owner of a one-member organization. `ctx` is a TenantContext (user, role, organization_id)."""
    if task.created_by != ctx.user.id:
        return True
    members = db.query(Membership).filter_by(company_id=task.company_id).count()
    return ctx.role == "owner" and members == 1


def load_task_for_update(db: Session, organization_id: int, task_id: int) -> Task | None:
    """Row-locked (FOR UPDATE on PostgreSQL), freshly read task of ONE organization; None when absent/other tenant."""
    q = (select(Task).where(Task.id == task_id, Task.company_id == organization_id)
         .with_for_update().execution_options(populate_existing=True))
    return db.execute(q).scalar_one_or_none()


# --- the transition service ------------------------------------------------------------------------------------
def _next_seq(db: Session, task: Task) -> int:
    return (db.execute(select(func.max(TaskEvent.seq)).where(TaskEvent.task_id == task.id)).scalar() or 0) + 1


def _append_event(db: Session, task: Task, *, operation: str, from_state, to_state: str, from_status, to_status: str,
                  actor_user_id, actor_kind: str, reason: str, details: dict | None, correlation_id: str) -> TaskEvent:
    ev = TaskEvent(organization_id=task.company_id, task_id=task.id, seq=_next_seq(db, task),
                   event_type=f"task.{operation}", operation=operation, from_state=from_state, to_state=to_state,
                   from_status=from_status, to_status=to_status, actor_user_id=actor_user_id, actor_kind=actor_kind,
                   reason=reason or "", details=_dumps(details or {}),
                   correlation_id=correlation_id or get_correlation_id() or "", occurred_at=now_utc())
    db.add(ev)
    db.flush()
    return ev


def _apply(db: Session, task: Task, to_state: str, *, actor_user_id, actor_kind, operation, reason, details,
           correlation_id, audit_action, reopen: bool) -> TaskEvent:
    if to_state not in STATES:
        raise ValueError(f"unknown journey state {to_state!r}")
    if actor_kind not in ("user", "system", "agent"):
        raise ValueError(f"unknown actor_kind {actor_kind!r}")
    if not _OPERATION.match(operation or ""):
        raise ValueError(f"invalid operation {operation!r}")
    from_state, from_status = task.journey_state, task.status
    if reopen:
        if from_state not in REOPENABLE:
            raise ProblemError(409, "invalid_task_transition", f"Task is {from_state}; only a closed task can be reopened")
        if not (reason or "").strip():
            raise ProblemError(422, "reason_required", "Reopening a task requires a reason")
        to_state = CREATED
    elif to_state not in TRANSITIONS.get(from_state, frozenset()):
        if from_state in REOPENABLE and to_state == CREATED:
            raise ProblemError(409, "task_reopen_required", f"Task is {from_state}; use the explicit reopen operation")
        raise ProblemError(409, "invalid_task_transition", f"Task cannot move from {from_state} to {to_state}")
    if to_state in _ENGINEERING_GUARDED and operation not in ENGINEERING_OPERATIONS and is_engineering_task(db, task):
        raise ProblemError(409, "engineering_task_governed",
                           "This engineering task advances only through its plan approval workflow")
    to_status = derive_status(to_state)
    db.flush()                                   # pending content edits are written first; the guard sees no state change
    now = now_utc()
    res = db.execute(update(Task).where(Task.id == task.id, Task.company_id == task.company_id,
                                        Task.journey_state == from_state)
                     .values(journey_state=to_state, status=to_status, updated_at=now)
                     .execution_options(synchronize_session=False))
    if res.rowcount != 1:
        raise ProblemError(409, "task_state_conflict", "Task was changed concurrently; reload and retry")
    set_committed_value(task, "journey_state", to_state)
    set_committed_value(task, "status", to_status)
    set_committed_value(task, "updated_at", now)
    ev = _append_event(db, task, operation=operation, from_state=from_state, to_state=to_state, from_status=from_status,
                       to_status=to_status, actor_user_id=actor_user_id, actor_kind=actor_kind, reason=reason,
                       details=details, correlation_id=correlation_id)
    payload = {"task_id": task.id, "organization_id": task.company_id, "operation": operation, "seq": ev.seq,
               "from_state": from_state, "to_state": to_state, "from_status": from_status, "to_status": to_status,
               "actor_kind": actor_kind, "actor_user_id": actor_user_id, "reason": reason or ""}
    append_audit_event(db, task.company_id, actor_user_id, audit_action or f"task.{operation}", "task", task.id,
                       {**payload, **(details or {})})
    enqueue_outbox_event(db, task.company_id, f"aurora.task.{operation}.v1", "task", task.id, payload)
    return ev


def is_engineering_task(db: Session, task: Task) -> bool:
    return db.execute(select(ExecutionArtifact.id).where(
        ExecutionArtifact.organization_id == task.company_id, ExecutionArtifact.task_id == task.id,
        ExecutionArtifact.kind == ENGINEERING_REQUEST_KIND).limit(1)).first() is not None


def transition(db: Session, task: Task, to_state: str, *, actor_user_id: int | None, actor_kind: str = "user",
               operation: str, reason: str = "", details: dict | None = None, correlation_id: str = "",
               audit_action: str | None = None) -> TaskEvent:
    """Move `task` (row-locked by the caller, see load_task_for_update) to `to_state`. No commit. Raises ProblemError
    409 invalid_task_transition / task_reopen_required / task_state_conflict. `operation` names the event
    (aurora.task.<operation>.v1, task_events.operation, audit action task.<operation> unless `audit_action` is given)."""
    return _apply(db, task, to_state, actor_user_id=actor_user_id, actor_kind=actor_kind, operation=operation,
                  reason=reason, details=details, correlation_id=correlation_id, audit_action=audit_action, reopen=False)


def reopen(db: Session, task: Task, *, actor_user_id: int | None, reason: str, actor_kind: str = "user",
           details: dict | None = None, correlation_id: str = "") -> TaskEvent:
    """The explicit governed operation (permission tasks.manage is checked by the caller): REJECTED / FAILED / CANCELLED /
    EXPIRED -> CREATED, reason required, recorded as event/audit/outbox `reopened`."""
    return _apply(db, task, CREATED, actor_user_id=actor_user_id, actor_kind=actor_kind, operation="reopened",
                  reason=reason, details=details, correlation_id=correlation_id, audit_action=None, reopen=True)


def record_created(db: Session, task: Task, *, actor_user_id: int | None, actor_kind: str = "user",
                   source: str = "api", correlation_id: str = "", announce: bool = False) -> TaskEvent:
    """Write the creation event (seq 1) for a freshly added task. Idempotent: a second call returns the first event.

    The v1 create route audits/publishes `task.created` itself (with its v1 task JSON), so by default this writes only
    the task_events row. Legacy creation paths pass ``announce=True`` so they too write the hash-chained audit event
    and the transactional-outbox event ``aurora.task.created.v1`` (same transaction, no commit)."""
    if task.id is None:
        db.flush()
    if (task.journey_state, task.status) != (CREATED, "pending"):
        raise ValueError("record_created needs a task in its initial state")
    first = db.execute(select(TaskEvent).where(TaskEvent.task_id == task.id, TaskEvent.seq == 1)).scalar_one_or_none()
    if first is not None:
        return first
    ev = _append_event(db, task, operation="created", from_state=None, to_state=CREATED, from_status=None,
                       to_status="pending", actor_user_id=actor_user_id, actor_kind=actor_kind, reason="",
                       details={"source": source}, correlation_id=correlation_id)
    if announce:
        payload = {"id": task.id, "task_id": task.id, "organization_id": task.company_id, "title": task.title,
                   "status": task.status, "journey_state": task.journey_state, "priority": task.priority,
                   "created_by": task.created_by, "assigned_to": task.assigned_to, "source": source,
                   "actor_kind": actor_kind, "actor_user_id": actor_user_id, "seq": ev.seq}
        append_audit_event(db, task.company_id, actor_user_id, "task.created", "task", task.id,
                           {"title": task.title, "source": source})
        enqueue_outbox_event(db, task.company_id, "aurora.task.created.v1", "task", task.id, payload)
    return ev


def record_event(db: Session, task: Task, *, operation: str, actor_user_id: int | None, actor_kind: str = "user",
                 details: dict | None = None, reason: str = "", correlation_id: str = "") -> TaskEvent:
    """Append a journey event that does NOT change the state (from_state = to_state = current): audit `task.<operation>`
    and outbox `aurora.task.<operation>.v1` in the caller's transaction (Phase 3: analysis_started, plan_proposed, ...)."""
    if actor_kind not in ("user", "system", "agent"):
        raise ValueError(f"unknown actor_kind {actor_kind!r}")
    if not _OPERATION.match(operation or ""):
        raise ValueError(f"invalid operation {operation!r}")
    db.flush()
    state, status = task.journey_state, task.status
    ev = _append_event(db, task, operation=operation, from_state=state, to_state=state, from_status=status,
                       to_status=status, actor_user_id=actor_user_id, actor_kind=actor_kind, reason=reason,
                       details=details, correlation_id=correlation_id)
    payload = {"task_id": task.id, "organization_id": task.company_id, "operation": operation, "seq": ev.seq,
               "from_state": state, "to_state": state, "actor_kind": actor_kind, "actor_user_id": actor_user_id,
               "reason": reason or ""}
    append_audit_event(db, task.company_id, actor_user_id, f"task.{operation}", "task", task.id,
                       {**payload, **(details or {})})
    enqueue_outbox_event(db, task.company_id, f"aurora.task.{operation}.v1", "task", task.id, payload)
    return ev


def list_events(db: Session, organization_id: int, task_id: int) -> list[TaskEvent]:
    return list(db.execute(select(TaskEvent).where(TaskEvent.organization_id == organization_id,
                                                   TaskEvent.task_id == task_id).order_by(TaskEvent.seq)).scalars())


# --- plans (no producer until Phase 3) ---------------------------------------------------------------------------
_STEP_COLUMNS = frozenset({"title", "description", "role", "depends_on"})


def save_plan(db: Session, task: Task, steps: list[dict], source: str, *, created_by: int | None = None,
              summary: str = "", status: str = "proposed", model_ref: str | None = None,
              prompt_ref: str | None = None, details: dict | None = None,
              content_digest: str | None = None) -> TaskPlan:
    """Append a new plan version (1, 2, ...) with its ordered steps. Each step: {title, description?, role?, depends_on?}.
    Phase 3: `details` (the full plan document) is stored in task_plans.details and the keys of each step beyond the
    columns in task_steps.details; `content_digest` (the plan digest) replaces the legacy digest formula. No commit."""
    if not steps:
        raise ValueError("a plan needs at least one step")
    version = (db.execute(select(func.max(TaskPlan.version)).where(TaskPlan.task_id == task.id)).scalar() or 0) + 1
    digest = content_digest or hashlib.sha256(_dumps({"summary": summary, "steps": steps}).encode()).hexdigest()
    plan = TaskPlan(organization_id=task.company_id, task_id=task.id, version=version, source=source, status=status,
                    summary=summary, model_ref=model_ref, prompt_ref=prompt_ref, content_digest=digest,
                    created_by=created_by, created_at=now_utc(),
                    details=_dumps(details) if details is not None else "{}")
    db.add(plan)
    db.flush()
    for pos, s in enumerate(steps, start=1):
        extra = {k: v for k, v in s.items() if k not in _STEP_COLUMNS} if details is not None else {}
        db.add(TaskStep(organization_id=task.company_id, plan_id=plan.id, task_id=task.id, position=pos,
                        title=str(s["title"])[:300], description=str(s.get("description", "")),
                        role=str(s.get("role", ""))[:60], depends_on=_dumps(list(s.get("depends_on", []))),
                        details=_dumps(extra)))
    db.flush()
    return plan


def latest_plan(db: Session, task: Task) -> tuple[TaskPlan, list[TaskStep]] | None:
    plan = db.execute(select(TaskPlan).where(TaskPlan.organization_id == task.company_id, TaskPlan.task_id == task.id)
                      .order_by(TaskPlan.version.desc()).limit(1)).scalar_one_or_none()
    if plan is None:
        return None
    steps = list(db.execute(select(TaskStep).where(TaskStep.plan_id == plan.id).order_by(TaskStep.position)).scalars())
    return plan, steps


# --- the guard --------------------------------------------------------------------------------------------------
def guard_before_flush(session: Session, flush_context, instances) -> None:
    """Reject direct writes of Task.status / Task.journey_state. A NEW task may only start as pending/CREATED
    (an unset value takes that default); everything else must go through transition()/reopen(), which write the
    columns with a compare-and-set UPDATE and therefore never appear here."""
    if not GUARD_ENFORCED:
        return
    for obj in session.new:
        if isinstance(obj, Task) and (obj.status not in (None, "pending") or obj.journey_state not in (None, CREATED)):
            raise RuntimeError("task state changed outside task_lifecycle")
    for obj in session.dirty:
        if isinstance(obj, Task):
            attrs = sa_inspect(obj).attrs
            if attrs.status.history.has_changes() or attrs.journey_state.history.has_changes():
                raise RuntimeError("task state changed outside task_lifecycle")
