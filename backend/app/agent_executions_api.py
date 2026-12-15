"""REST /api/v1 governed agent executions (aurora kernel, ADR-0008).

Runs INLINE inside the request (no Temporal/durable execution yet: a crash mid-run loses the run and nothing is
persisted; the client retries with the same Idempotency-Key). Identity is taken only from the authenticated user.
"""
from __future__ import annotations

import re
from typing import Callable

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.agent_kernel import (
    RUNNABLE_TASK_STATUSES, AgentKernel, approve_execution_result, execute_agent_on_task, execution_json,
    get_agent_kernel,
)
from app.enterprise_core import (
    TenantContext, build_tenant_dependencies, decode_cursor, encode_cursor, idempotency_complete, idempotency_release,
    idempotency_reserve, request_fingerprint,
)
from app.metrics import record_agent_execution
from app.models import KernelAgentExecution, Task
from app.problem import ProblemError

SCOPE = "agent_executions.run"


class ExecutionCreateIn(BaseModel):
    """No identity fields: `extra=forbid` makes any attempt to send requested_by/principal/tenant a 422."""
    model_config = ConfigDict(extra="forbid")
    task_id: int = Field(ge=1)
    agent_id: str = Field(min_length=1, max_length=100, pattern=r"^[a-z][a-z0-9_\-]*$")
    permissions: list[str] = Field(default_factory=list, max_length=50)
    payload: dict = Field(default_factory=dict)


class ResultApprovalIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_id: str = Field(min_length=1, max_length=36)


def create_agent_executions_router(current_user: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/v1/organizations/{organization_id}/agent-executions", tags=["agent-executions-v1"])
    _tenant, require_permission = build_tenant_dependencies(current_user)

    @router.post("", status_code=201)
    def run_agent(body: ExecutionCreateIn, ctx: TenantContext = Depends(require_permission("agents.manage")),
                  kernel: AgentKernel = Depends(get_agent_kernel),
                  idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        if not idempotency_key:
            raise ProblemError(428, "idempotency_key_required", "An Idempotency-Key header is required")
        if not re.match(r"^[A-Za-z0-9._:-]{8,200}$", idempotency_key):
            raise ProblemError(400, "idempotency_key_invalid", "Idempotency-Key must match [A-Za-z0-9._:-]{8,200}")
        fp = request_fingerprint(body.model_dump(mode="json"))
        # I3B-3: reserve the key (committed) BEFORE running, so concurrent duplicates never run the agent twice
        stored = idempotency_reserve(ctx.db, ctx, SCOPE, idempotency_key, fp)
        if stored:
            return JSONResponse(stored[1], status_code=stored[0], headers={"Idempotent-Replay": "true"})
        try:
            task = ctx.db.execute(select(Task).where(Task.id == body.task_id, Task.company_id == ctx.organization_id)
                                  ).scalar_one_or_none()
            if task is None:
                raise ProblemError(404, "task_not_found", "Task not found")
            if task.status not in RUNNABLE_TASK_STATUSES:
                raise ProblemError(409, "task_not_runnable", f"Task is {task.status}; agents run only on approved or "
                                   "in-progress tasks")
            row = execute_agent_on_task(ctx.db, kernel, ctx, task, body.agent_id, body.permissions, body.payload)
            out = execution_json(row)
            blocked = row._outcome if row.status == "blocked" else None
            if blocked is None:
                idempotency_complete(ctx.db, ctx, SCOPE, idempotency_key, 201, out)
            else:   # refusals are not stored: nothing ran, so a retry may run again
                idempotency_release(ctx.db, ctx, SCOPE, idempotency_key)
            ctx.db.commit()  # execution row + audit events + outbox events + idempotency record: one transaction
        except BaseException:
            ctx.db.rollback()
            try:
                idempotency_release(ctx.db, ctx, SCOPE, idempotency_key)
                ctx.db.commit()
            except Exception:  # pragma: no cover - the stale-reservation TTL still frees the key
                ctx.db.rollback()
            raise
        record_agent_execution(row.status, row._outcome.code, getattr(row, "_duration_seconds", None))
        if blocked is not None:  # refusal is audited and persisted; the caller gets a clear problem+json
            raise ProblemError(409, blocked.code or "agent_execution_refused", blocked.error or "refused")
        return JSONResponse(out, status_code=201)

    @router.get("")
    def list_executions(limit: int = Query(50, ge=1, le=200), cursor: str | None = None,
                        ctx: TenantContext = Depends(require_permission("agents.read"))):
        after = decode_cursor(cursor)
        q = select(KernelAgentExecution).where(KernelAgentExecution.organization_id == ctx.organization_id)
        if after is not None:
            q = q.where(KernelAgentExecution.id < after)
        rows = ctx.db.execute(q.order_by(KernelAgentExecution.id.desc()).limit(limit + 1)).scalars().all()
        page = rows[:limit]
        return {"items": [execution_json(r) for r in page],
                "next_cursor": encode_cursor(page[-1].id) if len(rows) > limit else None}

    def _load(ctx: TenantContext, execution_id: int, lock: bool = False) -> KernelAgentExecution:
        q = select(KernelAgentExecution).where(KernelAgentExecution.id == execution_id,
                                               KernelAgentExecution.organization_id == ctx.organization_id)
        row = ctx.db.execute(q.with_for_update() if lock else q).scalar_one_or_none()
        if row is None:
            raise ProblemError(404, "agent_execution_not_found", "Agent execution not found")
        return row

    @router.get("/{execution_id}")
    def get_execution(execution_id: int, ctx: TenantContext = Depends(require_permission("agents.read"))):
        return execution_json(_load(ctx, execution_id))

    @router.post("/{execution_id}/approve-result")
    def approve_result(execution_id: int, body: ResultApprovalIn,
                       ctx: TenantContext = Depends(require_permission("tasks.approve")),
                       kernel: AgentKernel = Depends(get_agent_kernel)):
        """Approver = the authenticated user. Needs a granted enterprise approval bound to this execution's
        result digest (operation agent.result.approve); the requester of the run cannot approve it."""
        row = _load(ctx, execution_id, lock=True)
        row = approve_execution_result(ctx.db, kernel, ctx, row, body.approval_id)
        out = execution_json(row)
        ctx.db.commit()
        return out

    return router
