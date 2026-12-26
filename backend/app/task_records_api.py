"""REST /api/v1 read access to durable execution records: plan, artifacts, verification records (Phase 1).

All reads are tenant-scoped (organization from the path, membership checked by build_tenant_dependencies; a task or
execution of another organization is a 404, never a 403). Artifact CONTENT of classification confidential/restricted
additionally needs `agents.manage`; metadata lists never include content.
"""
from __future__ import annotations

import json
from typing import Callable

from fastapi import APIRouter, Depends
from sqlalchemy import select

from app.enterprise_core import TenantContext, build_tenant_dependencies
from app.models import ExecutionArtifact, KernelAgentExecution, Task, VerificationRecord
from app.problem import ProblemError
from app.task_lifecycle import latest_plan

SENSITIVE_CLASSIFICATIONS = ("confidential", "restricted")
# Deny by default: only these classifications are readable with tasks.read / agents.read alone; any other value
# (confidential, restricted, unknown or malformed) needs agents.manage.
OPEN_CLASSIFICATIONS = ("public", "internal")


def _loads(raw: str, default):
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def artifact_meta_json(a: ExecutionArtifact) -> dict:
    return {"id": a.id, "ref": f"artifact:{a.id}", "organization_id": a.organization_id, "task_id": a.task_id,
            "execution_id": a.execution_id, "kind": a.kind, "media_type": a.media_type, "size_bytes": a.size_bytes,
            "sha256": a.sha256, "classification": a.classification, "producer": a.producer,
            "provenance": _loads(a.provenance, {}), "created_at": a.created_at.isoformat() if a.created_at else None}


def artifact_content_json(a: ExecutionArtifact) -> dict:
    out = artifact_meta_json(a)
    out["content"] = a.content
    out["json"] = _loads(a.content, None) if a.media_type == "application/json" else None
    return out


def verification_json(v: VerificationRecord) -> dict:
    return {"id": v.id, "organization_id": v.organization_id, "task_id": v.task_id, "execution_id": v.execution_id,
            "artifact_id": v.artifact_id, "verifier": v.verifier, "verifier_kind": v.verifier_kind,
            "subject_digest": v.subject_digest, "verdict": v.verdict, "findings": _loads(v.findings, []),
            "evidence": _loads(v.evidence, {}), "created_at": v.created_at.isoformat() if v.created_at else None}


def create_task_records_router(current_user: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/v1/organizations/{organization_id}", tags=["task-records-v1"])
    _tenant, require_permission = build_tenant_dependencies(current_user)

    def _task(ctx: TenantContext, task_id: int) -> Task:
        task = ctx.db.execute(select(Task).where(Task.id == task_id, Task.company_id == ctx.organization_id)
                              ).scalar_one_or_none()
        if task is None:
            raise ProblemError(404, "task_not_found", "Task not found")
        return task

    def _gate_content(ctx: TenantContext, a: ExecutionArtifact) -> None:
        if a.classification not in OPEN_CLASSIFICATIONS:
            ctx.require("agents.manage")   # 403 permission_denied for roles without it

    @router.get("/tasks/{task_id}/plan")
    def get_plan(task_id: int, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        task = _task(ctx, task_id)
        found = latest_plan(ctx.db, task)
        if found is None:
            return {"task_id": task.id, "plan": None, "steps": []}
        plan, steps = found
        return {"task_id": task.id,
                "plan": {"id": plan.id, "version": plan.version, "source": plan.source, "status": plan.status,
                         "summary": plan.summary, "model_ref": plan.model_ref, "prompt_ref": plan.prompt_ref,
                         "content_digest": plan.content_digest, "created_by": plan.created_by,
                         "created_at": plan.created_at.isoformat() if plan.created_at else None},
                "steps": [{"id": s.id, "position": s.position, "title": s.title, "description": s.description,
                           "role": s.role, "status": s.status, "depends_on": _loads(s.depends_on, [])}
                          for s in steps]}

    @router.get("/tasks/{task_id}/artifacts")
    def list_task_artifacts(task_id: int, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        task = _task(ctx, task_id)
        rows = ctx.db.execute(select(ExecutionArtifact).where(
            ExecutionArtifact.organization_id == ctx.organization_id, ExecutionArtifact.task_id == task.id
        ).order_by(ExecutionArtifact.created_at, ExecutionArtifact.id)).scalars().all()
        return {"items": [artifact_meta_json(a) for a in rows]}

    @router.get("/tasks/{task_id}/artifacts/{artifact_id}")
    def get_task_artifact(task_id: int, artifact_id: str, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        task = _task(ctx, task_id)
        a = ctx.db.execute(select(ExecutionArtifact).where(
            ExecutionArtifact.id == artifact_id, ExecutionArtifact.organization_id == ctx.organization_id,
            ExecutionArtifact.task_id == task.id)).scalar_one_or_none()
        if a is None:
            raise ProblemError(404, "artifact_not_found", "Artifact not found")
        _gate_content(ctx, a)
        return artifact_content_json(a)

    @router.get("/tasks/{task_id}/verifications")
    def list_task_verifications(task_id: int, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        task = _task(ctx, task_id)
        rows = ctx.db.execute(select(VerificationRecord).where(
            VerificationRecord.organization_id == ctx.organization_id, VerificationRecord.task_id == task.id
        ).order_by(VerificationRecord.created_at, VerificationRecord.id)).scalars().all()
        return {"items": [verification_json(v) for v in rows]}

    @router.get("/agent-executions/{execution_id}/artifacts")
    def list_execution_artifacts(execution_id: int, ctx: TenantContext = Depends(require_permission("agents.read"))):
        ex = ctx.db.execute(select(KernelAgentExecution).where(
            KernelAgentExecution.id == execution_id, KernelAgentExecution.organization_id == ctx.organization_id)
        ).scalar_one_or_none()
        if ex is None:
            raise ProblemError(404, "agent_execution_not_found", "Agent execution not found")
        rows = ctx.db.execute(select(ExecutionArtifact).where(
            ExecutionArtifact.organization_id == ctx.organization_id, ExecutionArtifact.execution_id == ex.id
        ).order_by(ExecutionArtifact.created_at, ExecutionArtifact.id)).scalars().all()
        items = []
        for a in rows:
            if a.classification not in OPEN_CLASSIFICATIONS:
                try:
                    ctx.require("agents.manage")
                except ProblemError:
                    items.append({**artifact_meta_json(a), "content": None, "json": None, "content_withheld": True})
                    continue
            items.append(artifact_content_json(a))
        return {"execution_id": ex.id, "items": items}

    return router
