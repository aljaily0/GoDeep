"""REST /api/v1 tasks over the existing `tasks` table (tenant-scoped, cursor-paginated, idempotent create).

Canonical Task API (AURORA Phase 1). Every state change goes through `app.task_lifecycle` (the single transition table,
durable task_events, chained audit, outbox); this module carries NO transition rules of its own. `tasks.status` keeps its
five values and is derived from the persisted `journey_state` (additive field in the responses).
Events (transactional outbox): aurora.task.created/started/completed/approved/rejected/cancelled/reopened.v1.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Callable, Literal

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.enterprise_core import (
    TenantContext, append_audit_event, build_tenant_dependencies, decode_cursor, enqueue_outbox_event, encode_cursor,
    idempotency_lookup, idempotency_store, request_fingerprint,
)
from app import task_lifecycle as lifecycle
from app.models import Membership, Task
from app.problem import ProblemError

STATUSES = ("pending", "approved", "rejected", "in_progress", "completed")


class TaskCreateIn(BaseModel):
    title: str = Field(min_length=2, max_length=240)
    description: str = Field(default="", max_length=10000)
    priority: Literal["low", "medium", "high", "urgent"] = "medium"
    assigned_to: int | None = None
    due_at: datetime | None = None

    @field_validator("title", mode="before")
    @classmethod
    def _strip_title(cls, v):
        return v.strip() if isinstance(v, str) else v      # I2B-10: validate length AFTER stripping


class TaskReviewIn(BaseModel):
    reason: str = Field(default="", max_length=2000)


def task_v1_json(t: Task) -> dict:
    return {"id": t.id, "organization_id": t.company_id, "title": t.title, "description": t.description,
            "status": t.status, "journey_state": t.journey_state, "priority": t.priority, "created_by": t.created_by, "assigned_to": t.assigned_to,
            "due_at": t.due_at.isoformat() if t.due_at else None,
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "updated_at": t.updated_at.isoformat() if t.updated_at else None}


def create_tasks_router(current_user: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/v1/organizations/{organization_id}/tasks", tags=["tasks-v1"])
    _tenant, require_permission = build_tenant_dependencies(current_user)

    @router.post("", status_code=201)
    def create_task(body: TaskCreateIn, ctx: TenantContext = Depends(require_permission("tasks.create")),
                    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        if not idempotency_key:
            raise ProblemError(428, "idempotency_key_required", "An Idempotency-Key header is required")
        if not re.match(r"^[A-Za-z0-9._:-]{8,200}$", idempotency_key):
            raise ProblemError(400, "idempotency_key_invalid", "Idempotency-Key must match [A-Za-z0-9._:-]{8,200}")
        fp = request_fingerprint(body.model_dump(mode="json"))
        stored = idempotency_lookup(ctx.db, ctx, "tasks.create", idempotency_key, fp)
        if stored:
            return JSONResponse(stored[1], status_code=stored[0], headers={"Idempotent-Replay": "true"})
        if body.assigned_to is not None and not ctx.db.query(Membership).filter_by(
                company_id=ctx.organization_id, user_id=body.assigned_to).first():
            raise ProblemError(422, "assignee_not_member", "Assignee is not a member of the organization")
        task = Task(company_id=ctx.organization_id, title=body.title.strip(), description=body.description,
                    priority=body.priority, created_by=ctx.user.id, assigned_to=body.assigned_to, due_at=body.due_at)
        ctx.db.add(task)
        ctx.db.flush()
        lifecycle.record_created(ctx.db, task, actor_user_id=ctx.user.id, source="api_v1")
        out = task_v1_json(task)
        append_audit_event(ctx.db, ctx.organization_id, ctx.user.id, "task.created", "task", task.id,
                           {"title": task.title})
        enqueue_outbox_event(ctx.db, ctx.organization_id, "aurora.task.created.v1", "task", task.id, out)
        idempotency_store(ctx.db, ctx, "tasks.create", idempotency_key, fp, 201, out)
        try:
            ctx.db.commit()
        except IntegrityError:
            ctx.db.rollback()
            raise ProblemError(409, "idempotency_conflict", "A request with this Idempotency-Key is in progress")
        return JSONResponse(out, status_code=201)

    @router.get("")
    def list_tasks(limit: int = Query(50, ge=1, le=200), cursor: str | None = None, status: str | None = Query(
                       default=None, pattern=r"^(pending|approved|in_progress|completed|rejected)$"),
                   ctx: TenantContext = Depends(require_permission("tasks.read"))):
        """Keyset pagination on id (newest first); next_cursor is null on the last page."""
        after = decode_cursor(cursor)
        q = select(Task).where(Task.company_id == ctx.organization_id)
        if status:
            q = q.where(Task.status == status)
        if after is not None:
            q = q.where(Task.id < after)
        rows = ctx.db.execute(q.order_by(Task.id.desc()).limit(limit + 1)).scalars().all()
        page = rows[:limit]
        return {"items": [task_v1_json(t) for t in page],
                "next_cursor": encode_cursor(page[-1].id) if len(rows) > limit else None}

    def _load(ctx: TenantContext, task_id: int, lock: bool = False) -> Task:
        q = select(Task).where(Task.id == task_id, Task.company_id == ctx.organization_id)
        task = ctx.db.execute(q.with_for_update() if lock else q).scalar_one_or_none()
        if task is None:
            raise ProblemError(404, "task_not_found", "Task not found")
        return task

    @router.get("/{task_id}")
    def get_task(task_id: int, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        return task_v1_json(_load(ctx, task_id))

    def _transition(task_id: int, ctx: TenantContext, source: str, target_state: str, operation: str, audit_action: str):
        task = lifecycle.load_task_for_update(ctx.db, ctx.organization_id, task_id)
        if task is None:
            raise ProblemError(404, "task_not_found", "Task not found")
        if task.status != source:
            raise ProblemError(409, "invalid_task_transition", f"Task is {task.status}; expected {source}")
        # Parity with legacy transition_task (I2B-2): operators only advance tasks assigned to them (or unassigned).
        if ctx.role == "operator" and task.assigned_to not in (None, ctx.user.id):
            raise ProblemError(403, "task_assigned_to_other", "Task is assigned to another member")
        # audit_action keeps the pre-Phase-1 audit names (task.in_progress / task.completed) for existing consumers.
        lifecycle.transition(ctx.db, task, target_state, actor_user_id=ctx.user.id, operation=operation,
                             audit_action=audit_action)
        out = task_v1_json(task)
        ctx.db.commit()
        return out

    @router.post("/{task_id}/start")
    def start_task(task_id: int, ctx: TenantContext = Depends(require_permission("tasks.update"))):
        return _transition(task_id, ctx, "approved", lifecycle.EXECUTING, "started", "task.in_progress")

    @router.post("/{task_id}/complete")
    def complete_task(task_id: int, ctx: TenantContext = Depends(require_permission("tasks.update"))):
        return _transition(task_id, ctx, "in_progress", lifecycle.COMPLETED, "completed", "task.completed")

    # --- governed operations: approve / reject (tasks.approve), cancel / reopen (tasks.manage) -------------------------
    def _governed(task_id: int, ctx: TenantContext, body: TaskReviewIn | None, idempotency_key: str | None, *,
                  scope: str, operation: str, to_state: str | None, reason_required: bool, review: bool):
        """Shared flow: optional Idempotency-Key replay, row lock, server-side rules, ONE service call, commit."""
        reason = (body.reason if body else "").strip()
        if reason_required and not reason:
            raise ProblemError(422, "reason_required", f"A reason is required for this operation ({operation})")
        fp = None
        if idempotency_key:
            if not re.match(r"^[A-Za-z0-9._:-]{8,200}$", idempotency_key):
                raise ProblemError(400, "idempotency_key_invalid", "Idempotency-Key must match [A-Za-z0-9._:-]{8,200}")
            fp = request_fingerprint({"task_id": task_id, "operation": operation, "reason": reason})
            stored = idempotency_lookup(ctx.db, ctx, scope, idempotency_key, fp)
            if stored:
                return JSONResponse(stored[1], status_code=stored[0], headers={"Idempotent-Replay": "true"})
        task = lifecycle.load_task_for_update(ctx.db, ctx.organization_id, task_id)
        if task is None:
            raise ProblemError(404, "task_not_found", "Task not found")
        if review and not lifecycle.can_review(ctx.db, ctx, task):
            raise ProblemError(403, "self_review_forbidden", lifecycle.SELF_REVIEW_DETAIL)
        if to_state is None:
            lifecycle.reopen(ctx.db, task, actor_user_id=ctx.user.id, reason=reason)
        else:
            lifecycle.transition(ctx.db, task, to_state, actor_user_id=ctx.user.id, operation=operation, reason=reason)
        out = task_v1_json(task)
        if fp:
            idempotency_store(ctx.db, ctx, scope, idempotency_key, fp, 200, out)
        try:
            ctx.db.commit()
        except IntegrityError:
            ctx.db.rollback()
            raise ProblemError(409, "idempotency_conflict", "A request with this Idempotency-Key is in progress")
        return JSONResponse(out, status_code=200)

    @router.post("/{task_id}/approve")
    def approve_task(task_id: int, body: TaskReviewIn | None = None,
                     ctx: TenantContext = Depends(require_permission("tasks.approve")),
                     idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        return _governed(task_id, ctx, body, idempotency_key, scope="tasks.approve", operation="approved",
                         to_state=lifecycle.APPROVED, reason_required=False, review=True)

    @router.post("/{task_id}/reject")
    def reject_task(task_id: int, body: TaskReviewIn | None = None,
                    ctx: TenantContext = Depends(require_permission("tasks.approve")),
                    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        return _governed(task_id, ctx, body, idempotency_key, scope="tasks.reject", operation="rejected",
                         to_state=lifecycle.REJECTED, reason_required=True, review=True)

    @router.post("/{task_id}/cancel")
    def cancel_task(task_id: int, body: TaskReviewIn | None = None,
                    ctx: TenantContext = Depends(require_permission("tasks.manage")),
                    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        return _governed(task_id, ctx, body, idempotency_key, scope="tasks.cancel", operation="cancelled",
                         to_state=lifecycle.CANCELLED, reason_required=True, review=False)

    @router.post("/{task_id}/reopen")
    def reopen_task(task_id: int, body: TaskReviewIn | None = None,
                    ctx: TenantContext = Depends(require_permission("tasks.manage")),
                    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        return _governed(task_id, ctx, body, idempotency_key, scope="tasks.reopen", operation="reopened",
                         to_state=None, reason_required=True, review=False)

    @router.get("/{task_id}/events")
    def task_events(task_id: int, ctx: TenantContext = Depends(require_permission("tasks.read")),
                    after_seq: int | None = Query(default=None, ge=0), limit: int | None = Query(default=None, ge=1, le=200)):
        """Without parameters: every event (as before). `after_seq` / `limit` page the timeline (Phase 4+5): items have
        seq > after_seq in ascending order and `next_after_seq` is the last returned seq (the value to poll with next)."""
        _load(ctx, task_id)
        events = lifecycle.list_events(ctx.db, ctx.organization_id, task_id)
        if after_seq is not None:
            events = [e for e in events if e.seq > after_seq]
        if limit is not None:
            events = events[:limit]
        next_after = events[-1].seq if events else (after_seq or 0)
        return {"next_after_seq": next_after, "items": [{"seq": e.seq, "event_type": e.event_type, "operation": e.operation,
                           "from_state": e.from_state, "to_state": e.to_state, "from_status": e.from_status,
                           "to_status": e.to_status, "actor_user_id": e.actor_user_id, "actor_kind": e.actor_kind,
                           "reason": e.reason, "details": json.loads(e.details or "{}"),
                           "correlation_id": e.correlation_id,
                           "occurred_at": e.occurred_at.isoformat() if e.occurred_at else None}
                          for e in events]}

    return router
