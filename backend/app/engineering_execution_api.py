"""REST /api/v1 governed engineering EXECUTION and task journey (AURORA Phase 4+5; contract section 5 of
docs/01-architecture/ai-architecture/ENGINEERING_EXECUTION.md). Same prefix as `engineering_api` (`.../engineering`).

Every route is tenant-scoped through `build_tenant_dependencies` (non-member = 404, RBAC, chained authz audit, RLS session);
a foreign task/execution is 404, never 403. This module holds no state-machine rules: task state changes go through
`app.task_lifecycle` (via `app.engineering_execution_service`), journey shapes come from `app.engineering_journey`.
Artifact content follows the Phase 1 rule: classification other than public/internal needs `agents.manage`.
Nothing here commits, pushes, merges or deploys: accepting a result is a recorded human decision.
"""
from __future__ import annotations

import re
from typing import Any, Callable

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import engineering_execution_service as exe
from app import engineering_journey as jny
from app import engineering_service as svc
from app import task_lifecycle as lifecycle
from app.agent_kernel import engineering_agent_enabled
from app.ai_gateway_service import session_factory_for
from app.config import settings
from app.enterprise_core import (
    TenantContext, build_tenant_dependencies, decode_cursor, encode_cursor, idempotency_lookup, idempotency_store,
    request_fingerprint)
from app.models import ExecutionArtifact, KernelAgentExecution, Task
from app.problem import ProblemError
from app.task_records_api import OPEN_CLASSIFICATIONS
from app.tasks_api import task_v1_json

_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._:-]{8,200}$")
_CHANGE = {"add": "added", "modify": "modified", "delete": "deleted"}
_SCAN_LIMIT = 500


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CancelIn(_Strict):
    reason: str = Field(min_length=3, max_length=2000)


class AcceptIn(_Strict):
    execution_id: int
    diff_sha256: str = Field(min_length=64, max_length=80)
    comment: str = Field(min_length=3, max_length=2000)


class RejectResultIn(_Strict):
    execution_id: int
    reason: str = Field(min_length=3, max_length=2000)


def advance_in_background(rt: svc.EngineeringRuntime, org: int, execution_id: int) -> None:
    """Best-effort immediate advance after the commit (tests replace this function); the worker recovers any run."""
    try:
        exe.advance_execution(rt, org, execution_id)
    except Exception:                                                       # noqa: BLE001 - the worker recovers the run
        exe.log.exception("engineering execution background advance failed (the worker will recover the run)")


def create_engineering_execution_router(current_user: Callable, kernel_provider: Callable[[], Any] | None = None) -> APIRouter:
    router = APIRouter(prefix="/api/v1/organizations/{organization_id}/engineering", tags=["engineering-execution-v1"])
    _tenant, require_permission = build_tenant_dependencies(current_user)

    def kernel():
        if kernel_provider is not None:
            return kernel_provider()
        from app.agent_kernel import get_agent_kernel
        return get_agent_kernel()

    def runtime(ctx: TenantContext) -> svc.EngineeringRuntime:
        return svc.EngineeringRuntime(session_factory_for(ctx.db), kernel, settings,
                                      gateway_factory=getattr(svc, "GATEWAY_FACTORY", None))

    # -- helpers -------------------------------------------------------------------------------------------------
    def can(ctx: TenantContext, permission: str) -> bool:
        try:
            ctx.require(permission)
            return True
        except ProblemError:
            return False

    def idem(key: str | None) -> str:
        if not key:
            raise ProblemError(428, "idempotency_key_required", "An Idempotency-Key header is required")
        if not _IDEMPOTENCY_KEY.match(key):
            raise ProblemError(400, "idempotency_key_invalid", "Idempotency-Key must match [A-Za-z0-9._:-]{8,200}")
        return key

    def refuse(exc: exe.ExecutionRefused) -> ProblemError:
        return ProblemError(exc.status, exc.code, exc.message)

    def load_task(ctx: TenantContext, task_id: int, *, lock: bool = False) -> Task:
        if lock:
            task = lifecycle.load_task_for_update(ctx.db, ctx.organization_id, task_id)
        else:
            task = ctx.db.execute(select(Task).where(Task.id == task_id, Task.company_id == ctx.organization_id)
                                  ).scalar_one_or_none()
        if task is None or not lifecycle.is_engineering_task(ctx.db, task):
            raise ProblemError(404, "task_not_found", "Task not found")
        return task

    def load_execution(ctx: TenantContext, execution_id: int) -> KernelAgentExecution:
        ex = exe.load_executor_execution(ctx.db, ctx.organization_id, execution_id)
        if ex is None:
            raise ProblemError(404, "execution_not_found", "Execution not found")
        return ex

    def env_for(ctx: TenantContext) -> jny.JourneyEnv:
        rt = runtime(ctx)

        def workflow_stage(task: Task, ex: KernelAgentExecution) -> str | None:
            if ex.agent_id == exe.EXECUTOR_AGENT_ID:
                return exe.stage_of(rt, ctx.organization_id, task.id, ex.id)
            return svc.stage_of(rt, ctx.organization_id, task.id, ex.id)

        return jny.JourneyEnv(
            db=ctx.db, org=ctx.organization_id, can=lambda p: can(ctx, p),
            can_review=lambda t: lifecycle.can_review(ctx.db, ctx, t), workflow_stage=workflow_stage, config=settings,
            agent_enabled=engineering_agent_enabled())

    def execution_view(ctx: TenantContext, ex: KernelAgentExecution, task: Task | None = None) -> dict:
        env = env_for(ctx)
        task = task or ctx.db.get(Task, ex.task_id)
        wf = exe.stage_of(runtime(ctx), ctx.organization_id, ex.task_id, ex.id) if ex.status == "running" else None
        analyses = jny.analysis_executions(env, task.id)
        stage = jny.stage_for(task, analyses[-1] if analyses else None, ex, wf)
        return jny.execution_json(env, ex, stage=stage, workflow_stage=wf)

    def gate_content(ctx: TenantContext, art: ExecutionArtifact) -> None:
        if art.classification not in OPEN_CLASSIFICATIONS:
            ctx.require("agents.manage")

    def artifact_or_404(ctx: TenantContext, ex: KernelAgentExecution, kind: str, code: str, what: str) -> ExecutionArtifact:
        art = svc.get_artifact(ctx.db, ctx.organization_id, ex.id, kind)
        if art is None:
            raise ProblemError(404, code, f"No {what} has been produced for this execution yet")
        gate_content(ctx, art)
        return art

    # ================================================================================================== task list
    @router.get("/tasks")
    def list_engineering_tasks(
            limit: int = Query(25, ge=1, le=100), cursor: str | None = None,
            stage: str | None = Query(default=None, pattern="^(" + "|".join(jny.STAGES) + ")$"),
            ctx: TenantContext = Depends(require_permission("tasks.read"))):
        """Engineering tasks only, newest first (keyset on task id). The stage is derived per task, so a stage filter scans
        at most _SCAN_LIMIT tasks per page; `next_cursor` continues after the last task examined."""
        env = env_for(ctx)
        after = decode_cursor(cursor)
        marked = select(ExecutionArtifact.task_id).where(ExecutionArtifact.organization_id == ctx.organization_id,
                                                         ExecutionArtifact.kind == svc.REQUEST_KIND)
        items: list[dict] = []
        scanned, last_id, more = 0, None, False
        while len(items) <= limit and scanned < _SCAN_LIMIT:
            q = select(Task).where(Task.company_id == ctx.organization_id, Task.id.in_(marked))
            if after is not None:
                q = q.where(Task.id < after)
            rows = ctx.db.execute(q.order_by(Task.id.desc()).limit(50)).scalars().all()
            if not rows:
                break
            for task in rows:
                scanned += 1
                after = task.id
                analyses = jny.analysis_executions(env, task.id)
                executions = exe.executor_executions(ctx.db, ctx.organization_id, task.id)
                tstage, _wf = jny._task_stage(env, task, analyses, executions)
                if stage is not None and tstage != stage:
                    continue
                if len(items) == limit:
                    more = True
                    break
                items.append(jny.summary_json(env, task, stage=tstage))
                last_id = task.id
            if more:
                break
            if len(rows) < 50:
                break
        return {"items": items, "next_cursor": encode_cursor(last_id) if more and last_id is not None else None}

    @router.get("/tasks/{task_id}/journey")
    def get_journey(task_id: int, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        return jny.journey_json(env_for(ctx), load_task(ctx, task_id))

    # ================================================================================================== executions
    @router.post("/tasks/{task_id}/executions", status_code=202)
    def start_execution(task_id: int, background: BackgroundTasks,
                        ctx: TenantContext = Depends(require_permission("tasks.update")),
                        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        key = idem(idempotency_key)
        fp = request_fingerprint({"task_id": task_id, "operation": "start_execution"})
        stored = idempotency_lookup(ctx.db, ctx, "engineering.execution.start", key, fp)
        if stored:
            return JSONResponse(stored[1], status_code=stored[0], headers={"Idempotent-Replay": "true"})
        task = load_task(ctx, task_id, lock=True)
        try:
            ex = exe.start_execution(ctx.db, org=ctx.organization_id, task=task, user_id=ctx.user.id, kernel=kernel(),
                                     config=settings)
        except exe.ExecutionRefused as exc:
            raise refuse(exc) from None
        out = {"execution_id": ex.id, "task": task_v1_json(task)}
        idempotency_store(ctx.db, ctx, "engineering.execution.start", key, fp, 202, out)
        rt = runtime(ctx)
        try:
            ctx.db.commit()
        except IntegrityError:
            ctx.db.rollback()
            raise ProblemError(409, "idempotency_conflict", "A request with this Idempotency-Key is in progress") from None
        background.add_task(advance_in_background, rt, ctx.organization_id, ex.id)
        return JSONResponse(out, status_code=202)

    @router.get("/tasks/{task_id}/executions")
    def list_executions(task_id: int, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        task = load_task(ctx, task_id)
        return {"items": [execution_view(ctx, ex, task)
                          for ex in reversed(exe.executor_executions(ctx.db, ctx.organization_id, task.id))]}

    @router.get("/executions/{execution_id}")
    def get_execution(execution_id: int, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        return execution_view(ctx, load_execution(ctx, execution_id))

    @router.post("/executions/{execution_id}/cancel", status_code=202)
    def cancel_execution(execution_id: int, body: CancelIn,
                         ctx: TenantContext = Depends(require_permission("tasks.update"))):
        ex = load_execution(ctx, execution_id)
        task = load_task(ctx, ex.task_id, lock=True)
        ctx.db.refresh(ex)
        try:
            changed = exe.cancel_execution(ctx.db, org=ctx.organization_id, ex=ex, task=task, user_id=ctx.user.id,
                                           reason=body.reason)
        except exe.ExecutionRefused as exc:
            raise refuse(exc) from None
        ctx.db.commit()
        if changed:                                    # host side AFTER the commit: kill containers, remove the checkout
            exe.after_stop(settings, ctx.organization_id, task.id, ex.id)
        return JSONResponse(execution_view(ctx, ex, task), status_code=202)

    @router.get("/executions/{execution_id}/changes")
    def get_changes(execution_id: int, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        ex = load_execution(ctx, execution_id)
        art = artifact_or_404(ctx, ex, exe.PROPOSAL_KIND, "changes_not_found", "change set")
        prop = svc.loads(art.content, {})
        ws_art = svc.get_artifact(ctx.db, ctx.organization_id, ex.id, exe.WORKSPACE_KIND)
        ws = svc.loads(ws_art.content, {}) if ws_art is not None else {}
        res_art = svc.get_artifact(ctx.db, ctx.organization_id, ex.id, exe.RESULT_KIND)
        res = svc.loads(res_art.content, {}) if res_art is not None else {}
        return {"base_commit": ws.get("base_commit"), "branch": ws.get("branch"), "result_tree": res.get("result_tree"),
                "diff_sha256": prop.get("diff_sha256"),
                "files": [{"path": c.get("path"), "change": _CHANGE.get(c.get("action"), c.get("action")),
                           "additions": c.get("additions", 0), "deletions": c.get("deletions", 0),
                           "plan_step_ids": c.get("plan_step_ids", [])} for c in prop.get("changes", [])],
                "diff": prop.get("diff", "")}

    @router.get("/executions/{execution_id}/checks")
    def get_checks(execution_id: int, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        ex = load_execution(ctx, execution_id)
        doc = svc.loads(artifact_or_404(ctx, ex, exe.CHECKS_KIND, "checks_not_found", "checks result").content, {})
        return {k: doc.get(k) for k in ("status", "profile", "build", "tests", "static_analysis", "secret_scan",
                                        "dependency_scan", "plan_coverage", "gate", "diff_sha256", "evidence")}

    @router.get("/executions/{execution_id}/verification")
    def get_verification(execution_id: int, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        ex = load_execution(ctx, execution_id)
        doc = svc.loads(artifact_or_404(ctx, ex, exe.VERIFICATION_KIND, "verification_not_found", "verification").content, {})
        return {k: doc.get(k) for k in ("verdict", "verifier", "findings", "evidence", "verified_at", "principal",
                                        "diff_sha256")}

    # ================================================================================================== review
    def review(task_id: int, ctx: TenantContext, *, decision: str, execution_id: int, diff_sha256: str | None,
               comment: str) -> dict:
        task = load_task(ctx, task_id, lock=True)
        if not lifecycle.can_review(ctx.db, ctx, task):
            raise ProblemError(403, "self_review_forbidden", lifecycle.SELF_REVIEW_DETAIL)
        try:
            details = exe.review_result(ctx.db, org=ctx.organization_id, task=task, user_id=ctx.user.id,
                                        execution_id=execution_id, decision=decision, diff_sha256=diff_sha256,
                                        comment=comment)
        except exe.ExecutionRefused as exc:
            raise refuse(exc) from None
        out = {"task": task_v1_json(task), "execution_id": execution_id, "decision": decision,
               "diff_sha256": details["diff_sha256"], "result_tree": details["result_tree"]}
        ctx.db.commit()
        exe.after_stop(settings, ctx.organization_id, task.id, execution_id)     # the decision is final: remove the checkout
        return out

    @router.post("/tasks/{task_id}/result/accept")
    def accept_result(task_id: int, body: AcceptIn, ctx: TenantContext = Depends(require_permission("tasks.approve"))):
        return review(task_id, ctx, decision="accepted", execution_id=body.execution_id, diff_sha256=body.diff_sha256,
                      comment=body.comment)

    @router.post("/tasks/{task_id}/result/reject")
    def reject_result(task_id: int, body: RejectResultIn, ctx: TenantContext = Depends(require_permission("tasks.approve"))):
        return review(task_id, ctx, decision="rejected", execution_id=body.execution_id, diff_sha256=None,
                      comment=body.reason)

    return router
