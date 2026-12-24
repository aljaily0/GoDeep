"""REST /api/v1 Engineering Intelligence (AURORA Phase 3; see docs/01-architecture/ai-architecture/ENGINEERING_INTELLIGENCE.md).

natural-language request -> AI interpretation (AI Gateway) -> authorized READ-ONLY repository inspection -> AI plan ->
deterministic validation -> independent verification -> human approval bound to plan VERSION + DIGEST -> governed
execution REQUEST (persisted, never executed: Phase 5 consumes it).

Every route is tenant-scoped through `build_tenant_dependencies` (non-member = 404, RBAC, chained authz audit, RLS
session). Foreign rows are 404, never 403. Absolute host paths never appear in a response. This module contains no
state-machine rules: task state changes go through `app.task_lifecycle`, approvals through `app.enterprise_core`.
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import timedelta
from typing import Any, Callable, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from aurora.engineering.agent import AGENT_REF
from aurora.engineering.execution import ProfileUnavailable, get_profile
from aurora.engineering.plan_validation import plan_digest, validate_plan
from aurora.engineering.verifier import VERIFIER_PRINCIPAL, verify_execution_request

from app import engineering_service as svc
from app import task_lifecycle as lifecycle
from app.agent_kernel import engineering_agent_enabled, redact_payload
from app.ai_gateway_service import session_factory_for
from app.config import settings
from app.engineering_repos import RepoAuthError, provider_for, repository_json, validate_registration
from app.enterprise_core import (
    CURRENT_POLICY_VERSION, TenantContext, append_audit_event, build_tenant_dependencies, check_approval_usable,
    consume_approval, enqueue_outbox_event, idempotency_lookup, idempotency_store, request_fingerprint)
from app.models import (
    EngineeringRepository, EnterpriseApproval, ExecutionArtifact, KernelAgentExecution, Task, TaskPlan, TaskStep,
    VerificationRecord, now_utc)
from app.problem import ProblemError
from app.task_records_api import OPEN_CLASSIFICATIONS
from app.tasks_api import task_v1_json

APPROVE_OPERATION = "engineering.plan.execute"
APPROVE_TARGET = "task_plan"
EXECUTION_REQUEST_DOC_VERSION = "engineering-execution-request/1"
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._:-]{8,200}$")
RATE_LIMIT, RATE_WINDOW = 5, 60.0

_REPO_ERROR_STATUS = {"repository_not_found": 404, "repository_disabled": 409, "repository_root_not_configured": 403,
                      "repository_not_allowlisted": 403, "repository_provider_unsupported": 422,
                      "repository_unavailable": 422}


# ------------------------------------------------------------------------------------------------- request bodies
class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RepositoryIn(_Strict):
    name: str = Field(min_length=2, max_length=120)
    root_key: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    relative_path: str = Field(min_length=1, max_length=500)
    classification: Literal["public", "internal", "confidential", "restricted"] = "internal"
    execution_profile: str | None = Field(default=None, min_length=1, max_length=40)   # Phase 4+5; validated against PROFILES

    @field_validator("name", mode="before")
    @classmethod
    def _strip(cls, v):
        return v.strip() if isinstance(v, str) else v


class AnalysisRequestIn(_Strict):
    repository_id: int
    title: str = Field(min_length=2, max_length=240)
    request: str = Field(min_length=10, max_length=8000)

    @field_validator("title", "request", mode="before")
    @classmethod
    def _strip(cls, v):
        return v.strip() if isinstance(v, str) else v


class ApproveIn(_Strict):
    plan_digest: str = Field(min_length=64, max_length=64)
    reason: str = Field(min_length=3, max_length=1000)


class RejectIn(_Strict):
    reason: str = Field(min_length=3, max_length=2000)


class ChangesIn(_Strict):
    feedback: str = Field(min_length=1, max_length=4000)


class ExecutionRequestIn(_Strict):
    plan_version: int = Field(ge=1)
    plan_digest: str = Field(min_length=64, max_length=64)


class ReanalyzeIn(_Strict):
    reason: str = Field(min_length=3, max_length=2000)


# ------------------------------------------------------------------------------------------------- rate limiting
_rate_lock = threading.Lock()
_rate: dict[tuple[int, int], deque] = defaultdict(deque)


def reset_rate_limits() -> None:
    with _rate_lock:
        _rate.clear()


def _rate_limited(org: int, user: int) -> bool:
    """Per-user, in-process sliding window (RATE_LIMIT requests per RATE_WINDOW seconds)."""
    now = time.monotonic()
    with _rate_lock:
        q = _rate[(org, user)]
        while q and now - q[0] > RATE_WINDOW:
            q.popleft()
        if len(q) >= RATE_LIMIT:
            return True
        q.append(now)
        return False


# ---------------------------------------------------------------------------------------------------------- router
def create_engineering_router(current_user: Callable, kernel_provider: Callable[[], Any] | None = None) -> APIRouter:
    router = APIRouter(prefix="/api/v1/organizations/{organization_id}/engineering", tags=["engineering-v1"])
    _tenant, require_permission = build_tenant_dependencies(current_user)

    def kernel():
        if kernel_provider is not None:
            return kernel_provider()
        from app.agent_kernel import get_agent_kernel
        return get_agent_kernel()

    def runtime(ctx: TenantContext) -> svc.EngineeringRuntime:
        return svc.EngineeringRuntime(session_factory_for(ctx.db), kernel, settings, gateway_factory=svc_gateway_factory())

    def svc_gateway_factory():
        return getattr(svc, "GATEWAY_FACTORY", None)

    def advance_in_background(rt: svc.EngineeringRuntime, org: int, execution_id: int) -> None:
        try:
            svc.advance_execution(rt, org, execution_id)
        except Exception:                                                   # noqa: BLE001 - the worker recovers the run
            svc.log.exception("engineering background advance failed (the worker will recover the run)")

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

    def repo_error(exc: RepoAuthError) -> ProblemError:
        return ProblemError(_REPO_ERROR_STATUS.get(exc.code, 409), exc.code, exc.message)

    def load_repo(ctx: TenantContext, repository_id: int) -> EngineeringRepository:
        row = ctx.db.execute(select(EngineeringRepository).where(
            EngineeringRepository.id == repository_id, EngineeringRepository.organization_id == ctx.organization_id)
        ).scalar_one_or_none()
        if row is None:
            raise ProblemError(404, "repository_not_found", "Repository not found")
        return row

    def load_task(ctx: TenantContext, task_id: int, *, lock: bool = False) -> Task:
        if lock:
            task = lifecycle.load_task_for_update(ctx.db, ctx.organization_id, task_id)
        else:
            task = ctx.db.execute(select(Task).where(Task.id == task_id, Task.company_id == ctx.organization_id)
                                  ).scalar_one_or_none()
        if task is None:
            raise ProblemError(404, "task_not_found", "Task not found")
        return task

    def engineering_executions(ctx: TenantContext, task_id: int) -> list[KernelAgentExecution]:
        return list(ctx.db.execute(select(KernelAgentExecution).where(
            KernelAgentExecution.organization_id == ctx.organization_id, KernelAgentExecution.task_id == task_id,
            KernelAgentExecution.agent_id == svc.AGENT_ID).order_by(KernelAgentExecution.id)).scalars())

    def latest_plan_row(ctx: TenantContext, task_id: int) -> TaskPlan | None:
        return ctx.db.execute(select(TaskPlan).where(
            TaskPlan.organization_id == ctx.organization_id, TaskPlan.task_id == task_id
        ).order_by(TaskPlan.version.desc()).limit(1)).scalar_one_or_none()

    def plan_row(ctx: TenantContext, task_id: int, version: int) -> TaskPlan:
        row = ctx.db.execute(select(TaskPlan).where(
            TaskPlan.organization_id == ctx.organization_id, TaskPlan.task_id == task_id,
            TaskPlan.version == version)).scalar_one_or_none()
        if row is None:
            raise ProblemError(404, "plan_not_found", "Plan version not found")
        return row

    def plan_doc_of(ctx: TenantContext, task: Task, plan: TaskPlan) -> tuple[dict, ExecutionArtifact]:
        """The plan document from its IMMUTABLE artifact; its digest must equal the stored plan digest (tamper check)."""
        art = svc.find_plan_artifact(ctx.db, ctx.organization_id, task.id, plan.version)
        if art is None:
            raise ProblemError(409, "plan_integrity_error", "The plan artifact is missing")
        doc = svc.loads(art.content, {})
        if plan_digest(doc) != plan.content_digest:
            raise ProblemError(409, "plan_integrity_error", "The stored plan does not match its digest")
        return doc, art

    def verification_of(ctx: TenantContext, task_id: int, kind: str, digest: str) -> VerificationRecord | None:
        return ctx.db.execute(select(VerificationRecord).where(
            VerificationRecord.organization_id == ctx.organization_id, VerificationRecord.task_id == task_id,
            VerificationRecord.verifier_kind == kind, VerificationRecord.subject_digest == digest
        ).order_by(VerificationRecord.created_at.desc(), VerificationRecord.id.desc())).scalars().first()

    def verification_json(v: VerificationRecord | None) -> dict | None:
        if v is None:
            return None
        return {"id": v.id, "verifier": v.verifier, "verifier_kind": v.verifier_kind, "verdict": v.verdict,
                "subject_digest": v.subject_digest, "findings": svc.loads(v.findings, []),
                "created_at": v.created_at.isoformat() if v.created_at else None}

    def approval_row(ctx: TenantContext, task_id: int, version: int) -> EnterpriseApproval | None:
        return ctx.db.execute(select(EnterpriseApproval).where(
            EnterpriseApproval.organization_id == ctx.organization_id,
            EnterpriseApproval.operation == APPROVE_OPERATION, EnterpriseApproval.target_type == APPROVE_TARGET,
            EnterpriseApproval.target_id == f"{task_id}:v{version}",
            # only rows this API writes (never pending / rejected generic rows)
            EnterpriseApproval.status.in_(("granted", "revoked"))
        ).order_by(EnterpriseApproval.created_at.desc(), EnterpriseApproval.id.desc())).scalars().first()

    def approval_json(a: EnterpriseApproval | None) -> dict | None:
        if a is None:
            return None
        return {"id": a.id, "status": a.status, "operation": a.operation, "target_id": a.target_id,
                "plan_digest": a.artifact_digest, "decided_by": a.decided_by, "requested_by": a.requested_by,
                "reason": a.decision_reason, "expires_at": a.expires_at.isoformat() if a.expires_at else None,
                "consumed_at": a.consumed_at.isoformat() if a.consumed_at else None,
                "created_at": a.created_at.isoformat() if a.created_at else None}

    def content_visible(ctx: TenantContext, classification: str, *, approver_ok: bool = False) -> bool:
        """Repository-derived content (findings, excerpts) of a confidential/restricted repository needs security.read
        (plans also let an approver, who must read what they approve, see them)."""
        return (classification in OPEN_CLASSIFICATIONS or can(ctx, "security.read")
                or (approver_ok and can(ctx, "tasks.approve")))

    def revoke_approvals(ctx: TenantContext, task_id: int, reason: str) -> list[str]:
        revoked = []
        rows = ctx.db.execute(select(EnterpriseApproval).where(
            EnterpriseApproval.organization_id == ctx.organization_id,
            EnterpriseApproval.operation == APPROVE_OPERATION, EnterpriseApproval.target_type == APPROVE_TARGET,
            EnterpriseApproval.target_id.like(f"{task_id}:v%"), EnterpriseApproval.status == "granted",
            EnterpriseApproval.consumed_at.is_(None))).scalars().all()
        for a in rows:
            a.status = "revoked"
            append_audit_event(ctx.db, ctx.organization_id, ctx.user.id, "approval.revoked", "approval", a.id,
                               {"reason": reason, "target_id": a.target_id, "artifact_digest": a.artifact_digest,
                                "operation": a.operation})
            revoked.append(a.id)
        return revoked

    def execution_request_artifact(ctx: TenantContext, task_id: int) -> ExecutionArtifact | None:
        return svc.find_artifact_by_task(ctx.db, ctx.organization_id, task_id, svc.EXECUTION_REQUEST_KIND)

    def request_doc_of(ctx: TenantContext, task_id: int) -> dict | None:
        art = svc.find_artifact_by_task(ctx.db, ctx.organization_id, task_id, svc.REQUEST_KIND)
        return svc.loads(art.content, {}) if art else None

    def task_event_rows(ctx: TenantContext, task_id: int) -> list[dict]:
        return [{"seq": e.seq, "event_type": e.event_type, "operation": e.operation, "from_state": e.from_state,
                 "to_state": e.to_state, "actor_user_id": e.actor_user_id, "actor_kind": e.actor_kind,
                 "reason": e.reason, "details": svc.loads(e.details, {}),
                 "occurred_at": e.occurred_at.isoformat() if e.occurred_at else None}
                for e in lifecycle.list_events(ctx.db, ctx.organization_id, task_id)]

    # -- journey ---------------------------------------------------------------------------------------------------
    def plan_summary(ctx: TenantContext, task: Task, plan: TaskPlan, *, full: bool) -> dict:
        val = svc.get_artifact(ctx.db, ctx.organization_id, _exec_of_plan(ctx, task, plan), f"engineering.validation.v{plan.version}")
        report = svc.loads(val.content, {}).get("report") if val else None
        out = {"version": plan.version, "status": plan.status, "plan_digest": plan.content_digest,
               "objective": plan.summary, "source": plan.source, "model_ref": plan.model_ref,
               "prompt_ref": plan.prompt_ref, "created_at": plan.created_at.isoformat() if plan.created_at else None,
               "validation": report,
               "verification": verification_json(verification_of(ctx, task.id, "engineering_plan", plan.content_digest))}
        steps = ctx.db.execute(select(TaskStep).where(TaskStep.plan_id == plan.id).order_by(TaskStep.position)).scalars().all()
        out["step_count"] = len(steps)
        if full:
            out["steps"] = [{"position": s.position, "title": s.title, "description": s.description,
                             "status": s.status, "depends_on": svc.loads(s.depends_on, []),
                             "details": svc.loads(s.details, {})} for s in steps]
        return out

    def _exec_of_plan(ctx: TenantContext, task: Task, plan: TaskPlan) -> int:
        art = svc.find_plan_artifact(ctx.db, ctx.organization_id, task.id, plan.version)
        return art.execution_id if art is not None and art.execution_id is not None else -1

    def journey(ctx: TenantContext, task: Task) -> dict:
        org = ctx.organization_id
        execs = engineering_executions(ctx, task.id)
        run, repository, interpretation, plan_out, approval, exec_request = None, None, None, None, None, None
        req = request_doc_of(ctx, task.id)
        repo_classification = (req or {}).get("repository", {}).get("classification", "internal")
        visible = content_visible(ctx, repo_classification, approver_ok=True)
        if execs:
            ex = execs[-1]
            run = {"execution_id": ex.id, "status": ex.status, "error_code": ex.error, "trace_id": ex.trace_id,
                   "agent": AGENT_REF, "stage": svc.stage_of(runtime(ctx), org, task.id, ex.id),
                   "attempt": len(execs), "created_at": ex.created_at.isoformat() if ex.created_at else None,
                   "completed_at": ex.completed_at.isoformat() if ex.completed_at else None}
            ctx_art = svc.get_artifact(ctx.db, org, ex.id, svc.CONTEXT_KIND)
            rev = svc.context_snapshot(ctx_art)[0].get("revision") if ctx_art else (req or {}).get("revision")
            repository = {**(req or {}).get("repository", {}), "revision": rev}
            interp = svc.get_artifact(ctx.db, org, ex.id, svc.INTERPRETATION_KIND)
            if interp is not None:
                d = svc.loads(interp.content, {})
                interpretation = {k: d.get(k) for k in ("intent", "summary", "requirements", "ambiguities",
                                                         "missing_information")}
                interpretation["inspection_requests"] = [
                    {"tool": r.get("tool"), "reason": r.get("reason")} for r in d.get("inspection_requests", [])]
                if not visible:
                    interpretation = {"content_withheld": True}
        latest = latest_plan_row(ctx, task.id)
        if latest is not None:
            plan_out = plan_summary(ctx, task, latest, full=False)
            if visible:
                try:
                    doc, _ = plan_doc_of(ctx, task, latest)
                    plan_out["findings"] = doc.get("findings")
                    plan_out["claims"] = doc.get("claims")
                except ProblemError:
                    plan_out["integrity_error"] = True
            else:
                plan_out["content_withheld"] = True
            approval = approval_json(approval_row(ctx, task.id, latest.version))
            art = execution_request_artifact(ctx, task.id)
            if art is not None:
                exec_request = svc.loads(art.content, {})
        return {"task": task_v1_json(task), "run": run, "repository": repository, "interpretation": interpretation,
                "plan": plan_out, "approval": approval, "execution_request": exec_request,
                "events": task_event_rows(ctx, task.id)}

    # ================================================================================================ repositories
    @router.post("/repositories", status_code=201)
    def register_repository(body: RepositoryIn, ctx: TenantContext = Depends(require_permission("security.manage"))):
        if body.execution_profile is not None:
            try:
                get_profile(body.execution_profile)
            except ProfileUnavailable as exc:
                raise ProblemError(422, exc.code, "Unknown execution profile") from None
        try:
            provider = validate_registration(ctx.organization_id, body.root_key, body.relative_path, body.name, settings)
        except RepoAuthError as exc:
            raise repo_error(exc) from None
        row = EngineeringRepository(
            organization_id=ctx.organization_id, name=body.name, provider=provider.provider_id, root_key=body.root_key,
            relative_path=body.relative_path.strip().replace("\\", "/"), classification=body.classification,
            status="active", execution_profile=body.execution_profile, created_by=ctx.user.id)
        ctx.db.add(row)
        try:
            ctx.db.flush()
        except IntegrityError:
            ctx.db.rollback()
            raise ProblemError(409, "repository_name_exists", "A repository with this name already exists") from None
        append_audit_event(ctx.db, ctx.organization_id, ctx.user.id, "engineering.repository.registered", "repository",
                           row.id, {"name": row.name, "root_key": row.root_key, "relative_path": row.relative_path,
                                    "classification": row.classification, "provider": row.provider,
                                    "execution_profile": row.execution_profile})
        out = repository_json(row)
        ctx.db.commit()
        return out

    @router.get("/repositories")
    def list_repositories(ctx: TenantContext = Depends(require_permission("software.read"))):
        rows = ctx.db.execute(select(EngineeringRepository).where(
            EngineeringRepository.organization_id == ctx.organization_id).order_by(EngineeringRepository.id)).scalars()
        return {"items": [repository_json(r) for r in rows]}

    @router.get("/repositories/{repository_id}")
    def get_repository(repository_id: int, ctx: TenantContext = Depends(require_permission("software.read"))):
        row = load_repo(ctx, repository_id)
        out = repository_json(row)
        try:
            out["revision"] = provider_for(row, settings, organization_id=ctx.organization_id).revision().to_dict()
            out["available"] = True
        except RepoAuthError as exc:
            out["revision"], out["available"], out["unavailable_reason"] = None, False, exc.code
        return out

    @router.post("/repositories/{repository_id}/disable")
    def disable_repository(repository_id: int, ctx: TenantContext = Depends(require_permission("security.manage"))):
        row = load_repo(ctx, repository_id)
        if row.status != "disabled":
            row.status = "disabled"
            append_audit_event(ctx.db, ctx.organization_id, ctx.user.id, "engineering.repository.disabled",
                               "repository", row.id, {"name": row.name})
        out = repository_json(row)
        ctx.db.commit()
        return out

    # ================================================================================================ analysis requests
    @router.post("/requests", status_code=202)
    def create_request(body: AnalysisRequestIn, background: BackgroundTasks,
                       ctx: TenantContext = Depends(require_permission("tasks.create")),
                       idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        ctx.require("software.read")
        key = idem(idempotency_key)
        fp = request_fingerprint(body.model_dump(mode="json"))
        stored = idempotency_lookup(ctx.db, ctx, "engineering.request", key, fp)
        if stored:
            return JSONResponse(stored[1], status_code=stored[0], headers={"Idempotent-Replay": "true"})
        if not engineering_agent_enabled():
            raise ProblemError(503, "engineering_agent_disabled", "The engineering agent is not enabled")
        if _rate_limited(ctx.organization_id, ctx.user.id):
            raise ProblemError(429, "rate_limited", "Too many engineering requests; retry in a minute")
        repo = load_repo(ctx, body.repository_id)
        try:
            provider = provider_for(repo, settings, organization_id=ctx.organization_id)
            revision = provider.revision().to_dict()
        except RepoAuthError as exc:
            raise repo_error(exc) from None
        rules: dict[str, int] = {}
        text = redact_payload(body.request, rules)            # secrets pasted into a request are never stored or sent
        task = Task(company_id=ctx.organization_id, title=body.title, description=text, priority="medium",
                    created_by=ctx.user.id)
        ctx.db.add(task)
        ctx.db.flush()
        lifecycle.record_created(ctx.db, task, actor_user_id=ctx.user.id, source="engineering", announce=True)
        ex = svc.start_run(ctx.db, org=ctx.organization_id, task=task, repo=repo, user_id=ctx.user.id,
                           title=body.title, request_text=text, revision=revision, redactions=sum(rules.values()))
        rt = runtime(ctx)
        out = {"task_id": task.id, "execution_id": ex.id, "journey": journey(ctx, task)}
        idempotency_store(ctx.db, ctx, "engineering.request", key, fp, 202, out)
        try:
            ctx.db.commit()
        except IntegrityError:
            ctx.db.rollback()
            raise ProblemError(409, "idempotency_conflict", "A request with this Idempotency-Key is in progress") from None
        background.add_task(advance_in_background, rt, ctx.organization_id, ex.id)
        return JSONResponse(out, status_code=202)

    @router.get("/tasks/{task_id}")
    def get_journey(task_id: int, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        return journey(ctx, load_task(ctx, task_id))

    @router.get("/tasks/{task_id}/plans")
    def list_plans(task_id: int, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        task = load_task(ctx, task_id)
        rows = ctx.db.execute(select(TaskPlan).where(TaskPlan.organization_id == ctx.organization_id,
                                                     TaskPlan.task_id == task.id).order_by(TaskPlan.version)).scalars()
        return {"task_id": task.id, "items": [plan_summary(ctx, task, p, full=False) for p in rows]}

    @router.get("/tasks/{task_id}/plans/{version}")
    def get_plan(task_id: int, version: int, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        task = load_task(ctx, task_id)
        plan = plan_row(ctx, task.id, version)
        out = plan_summary(ctx, task, plan, full=True)
        req = request_doc_of(ctx, task.id)
        classification = (req or {}).get("repository", {}).get("classification", "internal")
        if content_visible(ctx, classification, approver_ok=True):
            out["plan"], _ = plan_doc_of(ctx, task, plan)
        else:
            out["plan"], out["content_withheld"] = None, True
        out["approval"] = approval_json(approval_row(ctx, task.id, version))
        return out

    @router.get("/tasks/{task_id}/context")
    def get_context(task_id: int, ctx: TenantContext = Depends(require_permission("software.read"))):
        task = load_task(ctx, task_id)
        art = svc.find_artifact_by_task(ctx.db, ctx.organization_id, task.id, svc.CONTEXT_KIND)
        if art is None:
            raise ProblemError(404, "context_not_found", "No repository context has been collected for this task")
        doc = svc.loads(art.content, {})
        snap = doc.get("snapshot", {})
        out = {"task_id": task.id, "execution_id": art.execution_id, "revision": snap.get("revision"),
               "repository": doc.get("repository"), "evidence": snap.get("evidence", []),
               "invocations": snap.get("invocations", []), "sanitization": snap.get("sanitization"),
               "excerpt_digests": snap.get("excerpt_digests", {}), "withheld": snap.get("withheld", []),
               "limits": snap.get("limits")}
        classification = (doc.get("repository") or {}).get("classification", "internal")
        if classification in OPEN_CLASSIFICATIONS or can(ctx, "security.read"):
            out["excerpts"] = doc.get("excerpts", {})
        else:
            out["excerpts"], out["excerpts_withheld"] = None, True
        return out

    @router.post("/tasks/{task_id}/plans/{version}/validate")
    def revalidate_plan(task_id: int, version: int, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        task = load_task(ctx, task_id)
        plan = plan_row(ctx, task.id, version)
        doc, art = plan_doc_of(ctx, task, plan)
        ctx_art = svc.get_artifact(ctx.db, ctx.organization_id, art.execution_id, svc.CONTEXT_KIND)
        known = {e["id"] for e in svc.context_snapshot(ctx_art)[0].get("evidence", [])} if ctx_art else set()
        report = validate_plan(doc, expected_tenant=str(ctx.organization_id), expected_task_id=task.id,
                               plan_tenant=str(art.organization_id), plan_task_id=art.task_id, known_evidence_ids=known)
        return {"task_id": task.id, "version": version, "stored_status": plan.status, **report.to_dict()}

    # ================================================================================================ approval flow
    @router.post("/tasks/{task_id}/plans/{version}/approve")
    def approve_plan(task_id: int, version: int, body: ApproveIn,
                     ctx: TenantContext = Depends(require_permission("tasks.approve"))):
        task = load_task(ctx, task_id, lock=True)
        if task.journey_state != lifecycle.AWAITING_APPROVAL:
            raise ProblemError(409, "task_not_awaiting_approval", f"Task is {task.journey_state}; expected AWAITING_APPROVAL")
        if not lifecycle.can_review(ctx.db, ctx, task):
            raise ProblemError(403, "self_review_forbidden", lifecycle.SELF_REVIEW_DETAIL)
        plan = plan_row(ctx, task.id, version)
        latest = latest_plan_row(ctx, task.id)
        if latest is None or latest.version != version:
            raise ProblemError(409, "plan_version_stale", "A newer plan version exists; approve the latest version")
        if body.plan_digest != plan.content_digest:
            raise ProblemError(409, "plan_digest_mismatch", "The digest does not match this plan version")
        if plan.status != "validated":
            raise ProblemError(409, "plan_not_approvable", f"Plan is {plan.status}; only a validated plan can be approved")
        doc, _ = plan_doc_of(ctx, task, plan)                                   # tamper check (409 plan_integrity_error)
        ver = verification_of(ctx, task.id, "engineering_plan", plan.content_digest)
        if ver is None or ver.verdict != "pass":
            raise ProblemError(409, "plan_not_verified", "The independent verification did not pass")
        ttl = timedelta(seconds=settings.aurora_engineering_approval_ttl_seconds)
        approval = EnterpriseApproval(
            id=str(uuid.uuid4()), organization_id=ctx.organization_id, operation=APPROVE_OPERATION,
            target_type=APPROVE_TARGET, target_id=f"{task.id}:v{version}", artifact_digest=plan.content_digest,
            policy_version=CURRENT_POLICY_VERSION, status="granted", requested_by=task.created_by,
            decided_by=ctx.user.id, decision_reason=body.reason, decided_at=now_utc(), expires_at=now_utc() + ttl)
        ctx.db.add(approval)
        plan.status = "approved"
        ctx.db.flush()
        append_audit_event(ctx.db, ctx.organization_id, ctx.user.id, "approval.granted", "approval", approval.id,
                           {"reason": body.reason, "artifact_digest": approval.artifact_digest,
                            "policy_version": approval.policy_version, "operation": approval.operation,
                            "target_id": approval.target_id})
        enqueue_outbox_event(ctx.db, ctx.organization_id, "aurora.approval.granted.v1", "approval", approval.id,
                             approval_json(approval))
        lifecycle.transition(ctx.db, task, lifecycle.APPROVED, actor_user_id=ctx.user.id, operation="plan_approved",
                             reason=body.reason, details={"plan_version": version, "plan_digest": plan.content_digest,
                                                          "approval_id": approval.id,
                                                          "expires_at": approval.expires_at.isoformat()})
        out = {"task": task_v1_json(task), "plan_version": version, "approval": approval_json(approval)}
        ctx.db.commit()
        return out

    @router.post("/tasks/{task_id}/plans/{version}/reject")
    def reject_plan(task_id: int, version: int, body: RejectIn,
                    ctx: TenantContext = Depends(require_permission("tasks.approve"))):
        task = load_task(ctx, task_id, lock=True)
        if task.journey_state != lifecycle.AWAITING_APPROVAL:
            raise ProblemError(409, "task_not_awaiting_approval", f"Task is {task.journey_state}; expected AWAITING_APPROVAL")
        if not lifecycle.can_review(ctx.db, ctx, task):
            raise ProblemError(403, "self_review_forbidden", lifecycle.SELF_REVIEW_DETAIL)
        plan = plan_row(ctx, task.id, version)
        latest = latest_plan_row(ctx, task.id)
        if latest is None or latest.version != version:
            raise ProblemError(409, "plan_version_stale", "A newer plan version exists")
        plan.status = "rejected"
        revoke_approvals(ctx, task.id, "plan rejected")
        lifecycle.transition(ctx.db, task, lifecycle.REJECTED, actor_user_id=ctx.user.id, operation="rejected",
                             reason=body.reason, details={"plan_version": version, "plan_digest": plan.content_digest})
        out = {"task": task_v1_json(task), "plan_version": version, "plan_status": plan.status}
        ctx.db.commit()
        return out

    @router.post("/tasks/{task_id}/plans/{version}/request-changes", status_code=202)
    def request_changes(task_id: int, version: int, body: ChangesIn, background: BackgroundTasks,
                        ctx: TenantContext = Depends(require_permission("tasks.approve"))):
        task = load_task(ctx, task_id, lock=True)
        if task.journey_state not in (lifecycle.AWAITING_APPROVAL, lifecycle.APPROVED):
            raise ProblemError(409, "invalid_task_transition", f"Task is {task.journey_state}; changes cannot be requested")
        if not lifecycle.can_review(ctx.db, ctx, task):
            raise ProblemError(403, "self_review_forbidden", lifecycle.SELF_REVIEW_DETAIL)
        plan = plan_row(ctx, task.id, version)
        latest = latest_plan_row(ctx, task.id)
        if latest is None or latest.version != version:
            raise ProblemError(409, "plan_version_stale", "A newer plan version exists")
        if execution_request_artifact(ctx, task.id) is not None:
            raise ProblemError(409, "execution_already_requested", "An execution request already exists for this plan")
        req = request_doc_of(ctx, task.id)
        repo = load_repo(ctx, req["repository"]["id"])
        try:
            revision = provider_for(repo, settings, organization_id=ctx.organization_id).revision().to_dict()
        except RepoAuthError as exc:
            raise repo_error(exc) from None
        revoked = revoke_approvals(ctx, task.id, "plan changes requested")        # the approval dies with the version
        plan.status = "changes_requested"
        lifecycle.transition(ctx.db, task, lifecycle.PLANNING, actor_user_id=ctx.user.id, operation="plan_changes_requested",
                             reason=body.feedback, details={"plan_version": version, "plan_digest": plan.content_digest,
                                                            "revoked_approvals": revoked})
        previous = list(req.get("feedback", []))
        ex = svc.start_run(ctx.db, org=ctx.organization_id, task=task, repo=repo, user_id=ctx.user.id,
                           title=req.get("title", task.title), request_text=req["request_text"], revision=revision,
                           revision_attempt=int(req.get("revision_attempt", 0)) + 1,
                           feedback=previous + [body.feedback])
        rt = runtime(ctx)
        out = {"task": task_v1_json(task), "plan_version": version, "plan_status": plan.status,
               "revoked_approvals": revoked, "execution_id": ex.id}
        ctx.db.commit()
        background.add_task(advance_in_background, rt, ctx.organization_id, ex.id)
        return JSONResponse(out, status_code=202)

    # ================================================================================================ execution request
    @router.post("/tasks/{task_id}/execution-requests", status_code=201)
    def create_execution_request(task_id: int, body: ExecutionRequestIn,
                                 ctx: TenantContext = Depends(require_permission("tasks.update")),
                                 idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        key = idem(idempotency_key)
        fp = request_fingerprint({"task_id": task_id, **body.model_dump(mode="json")})
        stored = idempotency_lookup(ctx.db, ctx, "engineering.execution_request", key, fp)
        if stored:
            return JSONResponse(stored[1], status_code=stored[0], headers={"Idempotent-Replay": "true"})
        task = load_task(ctx, task_id, lock=True)
        if task.journey_state != lifecycle.APPROVED:
            raise ProblemError(409, "task_not_approved", f"Task is {task.journey_state}; expected APPROVED")
        latest = latest_plan_row(ctx, task.id)
        if latest is None or latest.version != body.plan_version:
            raise ProblemError(409, "plan_version_stale", "The plan version is not the latest approved version")
        if latest.content_digest != body.plan_digest:
            raise ProblemError(409, "plan_digest_mismatch", "The digest does not match this plan version")
        if latest.status != "approved":
            raise ProblemError(409, "plan_not_approved", f"Plan is {latest.status}")
        scope = kernel().kill_switch_scope(ctx.db, ctx.organization_id)       # emergency stop: refuse (fail closed on error)
        if scope is not None:
            raise ProblemError(503, "kill_switch_active", f"A {scope} kill switch is active; execution requests are refused")
        doc, plan_art = plan_doc_of(ctx, task, latest)
        ctx_art = svc.get_artifact(ctx.db, ctx.organization_id, plan_art.execution_id, svc.CONTEXT_KIND)
        snapshot = svc.context_snapshot(ctx_art)[0] if ctx_art else {}
        req = request_doc_of(ctx, task.id)
        repo = load_repo(ctx, (req or {}).get("repository", {}).get("id", -1))
        try:
            provider = provider_for(repo, settings, organization_id=ctx.organization_id)
            current = provider.revision().to_dict()
        except RepoAuthError as exc:
            raise repo_error(exc) from None
        if not svc.revision_matches(snapshot.get("revision", {}), current):
            raise ProblemError(409, "repository_revision_changed", "The repository changed since the plan was made")
        approval = approval_row(ctx, task.id, latest.version)
        if approval is None:
            raise ProblemError(409, "approval_not_found", "No approval exists for this plan version")
        binding = {"operation": APPROVE_OPERATION, "target_type": APPROVE_TARGET,
                   "target_id": f"{task.id}:v{latest.version}", "artifact_digest": latest.content_digest,
                   "policy_version": CURRENT_POLICY_VERSION}
        reason = check_approval_usable(approval, binding)
        if reason:
            append_audit_event(ctx.db, ctx.organization_id, ctx.user.id, "approval.consume_denied", "approval",
                               approval.id, {"reason": reason, "via": "engineering.execution_request"})
            ctx.db.commit()
            raise ProblemError(409, f"approval_{reason}", f"The approval cannot be used: {reason}")
        steps = doc.get("steps", [])
        capabilities = sorted({c for s in steps for c in s.get("required_capabilities", [])})
        permissions = sorted({p for s in steps for p in s.get("required_permissions", [])})
        request_doc = {
            "doc_version": EXECUTION_REQUEST_DOC_VERSION, "status": "pending_execution_phase",
            "task_id": task.id, "plan_id": latest.id, "plan_version": latest.version,
            "plan_digest": latest.content_digest, "approval_id": approval.id,
            "repository": {"id": repo.id, "name": repo.name, "provider": repo.provider,
                           "classification": repo.classification, "revision": current},
            "capabilities": capabilities, "permissions": permissions,
            "constraints": {"execute_in_phase": "5", "network_access": False, "shell_access": False,
                            "secret_access": False, "git_push": False, "git_merge": False, "deploy": False,
                            "original_repository_unchanged_until_phase5": True, "requires_isolated_sandbox": True},
            "verification_requirements": {"strategy": doc.get("verification_strategy", []),
                                          "acceptance_criteria": [a["id"] for a in doc.get("acceptance_criteria", [])],
                                          "independent_verification_required": True},
            "requested_by": ctx.user.id, "requested_at": now_utc().isoformat()}
        events = task_event_rows(ctx, task.id)
        outcome = verify_execution_request(
            request_doc, plan_doc=doc, approval={
                "artifact_digest": approval.artifact_digest, "target_id": approval.target_id, "status": approval.status,
                "decided_by": approval.decided_by, "decided_by_kind": "user", "id": approval.id},
            events=events, producer_principals={AGENT_REF, VERIFIER_PRINCIPAL, f"agent:{AGENT_REF}"})
        ctx.db.add(VerificationRecord(
            id=str(uuid.uuid4()), organization_id=ctx.organization_id, task_id=task.id, execution_id=plan_art.execution_id,
            artifact_id=plan_art.id, verifier=outcome.verifier, verifier_kind="engineering_execution_request",
            subject_digest=latest.content_digest, verdict=outcome.verdict, findings=svc._canon(list(outcome.findings)),
            evidence=svc._canon({**outcome.evidence, "verifier_principal": VERIFIER_PRINCIPAL,
                                 "plan_version": latest.version})))
        if outcome.verdict != "pass":
            append_audit_event(ctx.db, ctx.organization_id, ctx.user.id, "engineering.execution_request.denied", "task",
                               task.id, {"findings": [f.get("code") for f in outcome.findings]})
            ctx.db.commit()
            raise ProblemError(409, "execution_request_verification_failed",
                               "Verification refused the request: " + ", ".join(f.get("code", "?") for f in outcome.findings))
        consume_approval(ctx.db, ctx.organization_id, ctx.user.id, approval.id, binding)    # single use (409 + audit if not)
        if svc.get_artifact(ctx.db, ctx.organization_id, plan_art.execution_id, svc.EXECUTION_REQUEST_KIND) is not None:
            raise ProblemError(409, "execution_request_exists", "An execution request already exists for this plan")
        art = svc.put_artifact(ctx.db, org=ctx.organization_id, task_id=task.id, execution_id=plan_art.execution_id,
                               kind=svc.EXECUTION_REQUEST_KIND, doc=request_doc, producer=f"user:{ctx.user.id}",
                               classification=repo.classification,
                               provenance={"plan_digest": latest.content_digest, "approval_id": approval.id})
        lifecycle.record_event(ctx.db, task, operation="execution_requested", actor_user_id=ctx.user.id, details={
            "plan_version": latest.version, "plan_digest": latest.content_digest, "approval_id": approval.id,
            "artifact_id": art.id, "status": "pending_execution_phase"})
        enqueue_outbox_event(ctx.db, ctx.organization_id, "aurora.engineering.execution_requested.v1", "task", task.id,
                             {"task_id": task.id, "plan_version": latest.version, "plan_digest": latest.content_digest,
                              "artifact_id": art.id, "status": "pending_execution_phase"})
        out = {"artifact_id": art.id, "task_id": task.id, **request_doc}
        idempotency_store(ctx.db, ctx, "engineering.execution_request", key, fp, 201, out)
        try:
            ctx.db.commit()
        except IntegrityError:
            ctx.db.rollback()
            raise ProblemError(409, "idempotency_conflict", "A request with this Idempotency-Key is in progress") from None
        return JSONResponse(out, status_code=201)

    @router.get("/tasks/{task_id}/execution-request")
    def get_execution_request(task_id: int, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        task = load_task(ctx, task_id)
        art = execution_request_artifact(ctx, task.id)
        if art is None:
            raise ProblemError(404, "execution_request_not_found", "No execution request exists for this task")
        return {"artifact_id": art.id, "task_id": task.id, **svc.loads(art.content, {})}

    # ================================================================================================ reanalysis
    @router.post("/tasks/{task_id}/reanalyze", status_code=202)
    def reanalyze(task_id: int, body: ReanalyzeIn, background: BackgroundTasks,
                  ctx: TenantContext = Depends(require_permission("tasks.manage"))):
        if not engineering_agent_enabled():
            raise ProblemError(503, "engineering_agent_disabled", "The engineering agent is not enabled")
        task = load_task(ctx, task_id, lock=True)
        if task.journey_state != lifecycle.FAILED:
            raise ProblemError(409, "invalid_task_transition", f"Task is {task.journey_state}; only a FAILED task can be reanalyzed")
        req = request_doc_of(ctx, task.id)
        if req is None:
            raise ProblemError(409, "not_an_engineering_task", "This task has no engineering request")
        repo = load_repo(ctx, req["repository"]["id"])
        try:
            revision = provider_for(repo, settings, organization_id=ctx.organization_id).revision().to_dict()
        except RepoAuthError as exc:
            raise repo_error(exc) from None
        lifecycle.reopen(ctx.db, task, actor_user_id=ctx.user.id, reason=body.reason)
        ex = svc.start_run(ctx.db, org=ctx.organization_id, task=task, repo=repo, user_id=ctx.user.id,
                           title=req.get("title", task.title), request_text=req["request_text"], revision=revision,
                           revision_attempt=int(req.get("revision_attempt", 0)), feedback=list(req.get("feedback", [])))
        rt = runtime(ctx)
        out = {"task_id": task.id, "execution_id": ex.id, "task": task_v1_json(task)}
        ctx.db.commit()
        background.add_task(advance_in_background, rt, ctx.organization_id, ex.id)
        return JSONResponse(out, status_code=202)

    return router
