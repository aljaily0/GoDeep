"""REST /api/v1 tasks over the existing `tasks` table (tenant-scoped, cursor-paginated, idempotent create).

Lifecycle matches the legacy workflow: pending -> approved -> in_progress -> completed (rejected is terminal).
Events: aurora.task.created.v1 / aurora.task.started.v1 / aurora.task.completed.v1 via the transactional outbox.
"""
from __future__ import annotations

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
from app.models import Membership, Task, now_utc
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


def task_v1_json(t: Task) -> dict:
    return {"id": t.id, "organization_id": t.company_id, "title": t.title, "description": t.description,
            "status": t.status, "priority": t.priority, "created_by": t.created_by, "assigned_to": t.assigned_to,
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

    def _transition(task_id: int, ctx: TenantContext, source: str, target: str, event_type: str):
        task = _load(ctx, task_id, lock=True)
        if task.status != source:
            raise ProblemError(409, "invalid_task_transition", f"Task is {task.status}; expected {source}")
        # Parity with legacy transition_task (I2B-2): operators only advance tasks assigned to them (or unassigned).
        if ctx.role == "operator" and task.assigned_to not in (None, ctx.user.id):
            raise ProblemError(403, "task_assigned_to_other", "Task is assigned to another member")
        task.status, task.updated_at = target, now_utc()
        out = task_v1_json(task)
        append_audit_event(ctx.db, ctx.organization_id, ctx.user.id, f"task.{target}", "task", task.id,
                           {"from": source, "to": target})
        enqueue_outbox_event(ctx.db, ctx.organization_id, event_type, "task", task.id, out)
        ctx.db.commit()
        return out

    @router.post("/{task_id}/start")
    def start_task(task_id: int, ctx: TenantContext = Depends(require_permission("tasks.update"))):
        return _transition(task_id, ctx, "approved", "in_progress", "aurora.task.started.v1")

    @router.post("/{task_id}/complete")
    def complete_task(task_id: int, ctx: TenantContext = Depends(require_permission("tasks.update"))):
        return _transition(task_id, ctx, "in_progress", "completed", "aurora.task.completed.v1")

    return router
