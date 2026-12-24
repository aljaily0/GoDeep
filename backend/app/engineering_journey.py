"""Backend-authoritative journey of an engineering task (AURORA Phase 4+5, contract sections 4 and 5).

The frontend never computes a stage and never decides an action: it renders `stage`, `stages[]` and `available_actions[]`.
This module turns persisted facts (task state, analysis/executor executions, artifacts, task events, approvals,
verification records) into the `JourneySummary` / `Journey` / `Execution` shapes. It performs NO state change and contains
no transition rules (those live in `app.task_lifecycle`); an action is offered only when the state, the facts AND the
caller's permissions allow the matching route (the routes re-check everything: this is display, not authorization).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from aurora.engineering.execution import RESULT_VERIFIER_PRINCIPAL

from app import engineering_execution_service as exe
from app import engineering_service as svc
from app import task_lifecycle as lifecycle
from app.models import (AIUsageRecord, EngineeringRepository, EnterpriseApproval, KernelAgentExecution, Task, TaskPlan, TaskStep)
from app.task_records_api import OPEN_CLASSIFICATIONS

STAGES = ("request_created", "analyzing", "context_collection", "planning", "plan_validation", "awaiting_approval",
          "approved", "execution_queued", "executing", "build_and_test", "independent_verification", "awaiting_review",
          "completed", "rejected", "failed", "cancelled")
_RAIL = STAGES[:12]                                           # the path every task walks; the terminal stage is appended
_TERMINAL = frozenset({"completed", "rejected", "failed", "cancelled"})
ACTIONS = ("approve_plan", "reject_plan", "request_changes", "create_execution_request", "start_execution",
           "cancel_execution", "accept_result", "reject_result", "reanalyze")
STALE_AFTER_SECONDS = 5
APPROVE_OPERATION, APPROVE_TARGET = "engineering.plan.execute", "task_plan"

# task event operation -> the stage it proves was reached (first occurrence gives the timestamp)
_OP_STAGE = {
    "created": "request_created", "analysis_started": "analyzing", "context_collected": "context_collection",
    "plan_proposed": "planning", "plan_validated": "plan_validation", "plan_verified": "plan_validation",
    "plan_ready": "awaiting_approval", "plan_approved": "approved", "execution_started": "executing",
    "build_completed": "build_and_test", "verification_started": "independent_verification",
    "result_ready": "awaiting_review"}
_TERMINAL_OPS = {"result_accepted": "completed", "result_rejected": "rejected", "rejected": "rejected",
                 "analysis_failed": "failed", "execution_failed": "failed", "cancelled": "cancelled",
                 "execution_cancelled": "cancelled", "expired": "failed"}


def stage_for(task: Task, analysis_execution: KernelAgentExecution | None, execution: KernelAgentExecution | None,
              workflow_stage: str | None) -> str:
    """Contract section 4. `workflow_stage` is the pending activity of the workflow that is relevant for the state
    (analysis workflow while CREATED..PLANNING, execution workflow while EXECUTING)."""
    s = task.journey_state
    if s == lifecycle.CREATED:
        return "request_created"
    if s == lifecycle.ANALYZING:
        return "context_collection" if workflow_stage == "eng.collect_context" else "analyzing"
    if s == lifecycle.PLANNING:
        return "plan_validation" if workflow_stage in ("eng.persist_plan", "eng.verify_plan") else "planning"
    if s == lifecycle.AWAITING_APPROVAL:
        return "awaiting_approval"
    if s == lifecycle.APPROVED:
        return "execution_queued" if execution is not None and execution.status == "running" else "approved"
    if s == lifecycle.EXECUTING:
        return "build_and_test" if workflow_stage == "exe.build_test" else "executing"
    if s == lifecycle.VERIFYING:
        return "awaiting_review" if execution is not None and execution.status == "succeeded" else "independent_verification"
    return {lifecycle.COMPLETED: "completed", lifecycle.REJECTED: "rejected", lifecycle.FAILED: "failed",
            lifecycle.CANCELLED: "cancelled", lifecycle.EXPIRED: "failed"}.get(s, "failed")


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


@dataclass
class JourneyEnv:
    """What the journey needs from the host (all callables are cheap and side-effect free)."""
    db: Session
    org: int
    can: Callable[[str], bool]                          # caller has permission
    can_review: Callable[[Task], bool]                  # caller may review this task (self-review rule)
    workflow_stage: Callable[[Task, KernelAgentExecution], str | None]
    config: Any
    agent_enabled: bool
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)


# --------------------------------------------------------------------------------------------------------- loaders
def analysis_executions(env: JourneyEnv, task_id: int) -> list[KernelAgentExecution]:
    return list(env.db.execute(select(KernelAgentExecution).where(
        KernelAgentExecution.organization_id == env.org, KernelAgentExecution.task_id == task_id,
        KernelAgentExecution.agent_id == svc.AGENT_ID).order_by(KernelAgentExecution.id)).scalars())


def _request_doc(env: JourneyEnv, task_id: int) -> dict:
    art = svc.find_artifact_by_task(env.db, env.org, task_id, svc.REQUEST_KIND)
    return svc.loads(art.content, {}) if art is not None else {}


def _latest_plan(env: JourneyEnv, task_id: int) -> TaskPlan | None:
    return env.db.execute(select(TaskPlan).where(TaskPlan.organization_id == env.org, TaskPlan.task_id == task_id)
                          .order_by(TaskPlan.version.desc()).limit(1)).scalar_one_or_none()


def _approval(env: JourneyEnv, task_id: int, version: int) -> EnterpriseApproval | None:
    return env.db.execute(select(EnterpriseApproval).where(
        EnterpriseApproval.organization_id == env.org, EnterpriseApproval.operation == APPROVE_OPERATION,
        EnterpriseApproval.target_type == APPROVE_TARGET, EnterpriseApproval.target_id == f"{task_id}:v{version}",
        EnterpriseApproval.status.in_(("granted", "revoked"))
    ).order_by(EnterpriseApproval.created_at.desc(), EnterpriseApproval.id.desc())).scalars().first()


def _relevant_stage(env: JourneyEnv, task: Task, analysis: KernelAgentExecution | None,
                    execution: KernelAgentExecution | None) -> str | None:
    """The workflow stage that matters for the current state (queried only for in-flight states)."""
    if task.journey_state in (lifecycle.ANALYZING, lifecycle.PLANNING) and analysis is not None:
        return env.workflow_stage(task, analysis)
    if task.journey_state in (lifecycle.EXECUTING, lifecycle.APPROVED, lifecycle.VERIFYING) and execution is not None \
            and execution.status == "running":
        return env.workflow_stage(task, execution)
    return None


def _task_stage(env: JourneyEnv, task: Task, analyses: list, executions: list) -> tuple[str, str | None]:
    analysis, execution = (analyses[-1] if analyses else None), (executions[-1] if executions else None)
    wf = _relevant_stage(env, task, analysis, execution)
    return stage_for(task, analysis, execution, wf), wf


# ---------------------------------------------------------------------------------------------------------- shapes
def summary_json(env: JourneyEnv, task: Task, *, stage: str | None = None) -> dict:
    analyses, executions = analysis_executions(env, task.id), exe.executor_executions(env.db, env.org, task.id)
    if stage is None:
        stage, _ = _task_stage(env, task, analyses, executions)
    repo = _request_doc(env, task.id).get("repository") or {}
    plan = _latest_plan(env, task.id)
    return {"task_id": task.id, "title": task.title, "stage": stage, "journey_state": task.journey_state,
            "repository": {"id": repo.get("id"), "name": repo.get("name")} if repo else None,
            "updated_at": _iso(task.updated_at), "plan_version": plan.version if plan else None,
            "latest_execution_id": executions[-1].id if executions else None}


def execution_json(env: JourneyEnv, ex: KernelAgentExecution, *, stage: str, workflow_stage: str | None,
                   repo_profile: str | None = None) -> dict:
    db, org = env.db, env.org
    ws_art = svc.get_artifact(db, org, ex.id, exe.WORKSPACE_KIND)
    ws = svc.loads(ws_art.content, {}) if ws_art is not None else {}
    prop_art = svc.get_artifact(db, org, ex.id, exe.PROPOSAL_KIND)
    prop = svc.loads(prop_art.content, {}) if prop_art is not None else {}
    res_art = svc.get_artifact(db, org, ex.id, exe.RESULT_KIND)
    res = svc.loads(res_art.content, {}) if res_art is not None else {}
    ver_art = svc.get_artifact(db, org, ex.id, exe.VERIFICATION_KIND)
    ver = svc.loads(ver_art.content, {}) if ver_art is not None else {}
    req = _request_doc(env, ex.task_id).get("repository") or {}
    profile_id = ws.get("profile") or repo_profile
    profile = exe.profile_display(profile_id)
    prov = prop.get("provenance") or {}
    usage = prov.get("usage") or {}
    model = ({"provider": prov.get("provider"), "model": prov.get("model"), "prompt_version": prop.get("prompt_version")}
             if prop else None)
    cost = None
    rows = db.execute(select(AIUsageRecord).where(
        AIUsageRecord.organization_id == org, AIUsageRecord.task_id == ex.task_id,
        AIUsageRecord.execution_id == str(ex.id), AIUsageRecord.purpose == "engineering_codegen")).scalars().all()
    if rows:
        cost = sum((r.cost_reported if r.cost_reported is not None else (r.cost_estimated or 0.0)) for r in rows)
    start, end = _aware(ex.created_at), _aware(ex.completed_at)
    elapsed = ((end or env.now()) - start).total_seconds() if start else None
    status = "queued" if ex.status == "running" and workflow_stage == "queued" else ex.status
    return {
        "execution_id": ex.id, "task_id": ex.task_id, "status": status, "stage": stage, "error": ex.error,
        "agent": {"id": exe.EXECUTOR_AGENT_ID, "version": exe.EXECUTOR_AGENT_VERSION},
        "verifier": {"principal": RESULT_VERIFIER_PRINCIPAL},
        "profile": ({"id": profile["id"], "image": profile["image"], "language": profile["language"],
                     "build_command": profile["build_command"], "test_command": profile["test_command"],
                     "known_limitations": profile["known_limitations"]} if profile else None),
        "sandbox": ({"runtime": "docker", "network": profile["network"], "cpus": profile["cpus"],
                     "memory": profile["memory"], "pids": profile["pids"], "timeout_seconds": profile["timeout_seconds"]}
                    if profile else None),
        "started_at": _iso(ex.created_at), "completed_at": _iso(ex.completed_at),
        "elapsed_seconds": round(elapsed, 3) if elapsed is not None else None, "model": model,
        "usage": ({"tokens": usage.get("total_tokens"), "cost": cost} if prop else None),
        "plan_version": (_request_exec_plan(env, ex).get("plan_version")), "plan_digest": _request_exec_plan(env, ex).get("plan_digest"),
        "base_commit": ws.get("base_commit") or res.get("base_commit"), "result_tree": res.get("result_tree"),
        "warnings": [{"code": f.get("code"), "path": f.get("path"), "message": f.get("message")}
                     for f in (ver.get("findings") or []) if f.get("severity") == "warning"],
        "repository_id": req.get("id")}


def _request_exec_plan(env: JourneyEnv, ex: KernelAgentExecution) -> dict:
    art = svc.find_artifact_by_task(env.db, env.org, ex.task_id, svc.EXECUTION_REQUEST_KIND)
    return svc.loads(art.content, {}) if art is not None else {}


def _review(events) -> dict | None:
    for e in reversed(events):
        if e.operation in ("result_accepted", "result_rejected"):
            return {"decision": "accepted" if e.operation == "result_accepted" else "rejected",
                    "by": e.actor_user_id, "at": _iso(e.occurred_at), "comment": e.reason or None}
    return None


def stage_rail(stage: str, events, execution: KernelAgentExecution | None) -> list[dict]:
    reached: dict[str, str | None] = {}
    terminal_at: str | None = None
    for e in events:
        key = _OP_STAGE.get(e.operation)
        if key and key not in reached:
            reached[key] = _iso(e.occurred_at)
        if e.operation in _TERMINAL_OPS:
            terminal_at = _iso(e.occurred_at)
    if execution is not None:
        reached.setdefault("execution_queued", _iso(execution.created_at))
    terminal = stage in _TERMINAL
    if terminal:
        last = max((_RAIL.index(k) for k in reached if k in _RAIL), default=0)
    else:
        last = _RAIL.index(stage) if stage in _RAIL else 0
    out = []
    for i, key in enumerate(_RAIL):
        at = reached.get(key)
        if i < last or (terminal and i == last and stage != "failed"):
            status = "done" if at is not None else "skipped"
        elif i == last:
            status = "failed" if terminal else "current"          # terminal failure: the stage it died in
        else:
            status = "pending"
        out.append({"key": key, "status": status, "at": at if status != "pending" else None})
    if terminal:
        out.append({"key": stage, "status": "done" if stage == "completed" else "failed" if stage == "failed" else "current",
                    "at": terminal_at})
    else:
        out.append({"key": "completed", "status": "pending", "at": None})
    return out


def available_actions(env: JourneyEnv, task: Task, *, plan: TaskPlan | None, has_request: bool,
                      execution: KernelAgentExecution | None, verdict: str | None) -> list[str]:
    """Actions the caller may take NOW: state AND facts AND permissions."""
    s, can = task.journey_state, env.can
    reviewer = env.can_review(task)
    running = execution is not None and execution.status == "running"
    out: list[str] = []
    if s == lifecycle.AWAITING_APPROVAL and plan is not None and reviewer and can("tasks.approve"):
        if plan.status == "validated":
            out.append("approve_plan")
        out.append("reject_plan")
    if s in (lifecycle.AWAITING_APPROVAL, lifecycle.APPROVED) and plan is not None and not has_request \
            and reviewer and can("tasks.approve"):
        out.append("request_changes")
    if s == lifecycle.APPROVED and not has_request and can("tasks.update"):
        out.append("create_execution_request")
    if s == lifecycle.APPROVED and has_request and not running and exe.executor_enabled(env.config) \
            and env.agent_enabled and can("tasks.update"):
        out.append("start_execution")
    if running and can("tasks.update"):
        out.append("cancel_execution")
    if s == lifecycle.VERIFYING and execution is not None and execution.status == "succeeded" and reviewer \
            and can("tasks.approve"):
        if verdict == "pass":
            out.append("accept_result")
        if verdict in ("pass", "fail"):
            out.append("reject_result")
    if s == lifecycle.FAILED and can("tasks.manage") and env.agent_enabled:
        out.append("reanalyze")
    return [a for a in ACTIONS if a in out]


def journey_json(env: JourneyEnv, task: Task) -> dict:
    db, org = env.db, env.org
    analyses, executions = analysis_executions(env, task.id), exe.executor_executions(db, org, task.id)
    stage, wf = _task_stage(env, task, analyses, executions)
    analysis = analyses[-1] if analyses else None
    execution = executions[-1] if executions else None
    summary = summary_json(env, task, stage=stage)
    req = _request_doc(env, task.id)
    repo_info = req.get("repository") or {}
    classification = repo_info.get("classification", "internal")
    visible = classification in OPEN_CLASSIFICATIONS or env.can("security.read") or env.can("tasks.approve")
    events = lifecycle.list_events(db, org, task.id)

    interpretation = None
    if analysis is not None:
        art = svc.get_artifact(db, org, analysis.id, svc.INTERPRETATION_KIND)
        if art is not None:
            d = svc.loads(art.content, {})
            interpretation = ({k: d.get(k) for k in ("intent", "summary", "requirements", "ambiguities", "missing_information")}
                              if visible else {"content_withheld": True})

    plan = _latest_plan(env, task.id)
    plan_out = None
    if plan is not None:
        val_art = svc.find_artifact_by_task(db, org, task.id, f"engineering.validation.v{plan.version}")
        report = (svc.loads(val_art.content, {}).get("report") or {}) if val_art is not None else {}
        appr = _approval(env, task.id, plan.version)
        plan_out = {"version": plan.version, "status": plan.status, "digest": plan.content_digest,
                    "plan_digest": plan.content_digest, "objective": plan.summary,
                    "step_count": len(db.execute(select(TaskStep.id).where(TaskStep.plan_id == plan.id)).all()),
                    "validation": ({"valid": bool(report.get("valid")), "issues": report.get("issues", [])}
                                   if report else None),
                    "approval": ({"id": appr.id, "status": appr.status, "decided_by": appr.decided_by,
                                  "decided_at": _iso(appr.decided_at)} if appr is not None else None)}
    req_art = svc.find_artifact_by_task(db, org, task.id, svc.EXECUTION_REQUEST_KIND)
    req_doc = svc.loads(req_art.content, {}) if req_art is not None else None
    ver = exe.result_verification(db, org, execution.id) if execution is not None else None
    verdict = None
    if ver is not None:
        verdict = (svc.loads(ver.evidence, {}) or {}).get("verdict_detail") or ver.verdict
    repo_row = db.get(EngineeringRepository, repo_info.get("id")) if repo_info.get("id") else None
    out = dict(summary)
    out.update({
        "request": {"text": req.get("request_text"), "requested_by": task.created_by, "created_at": _iso(task.created_at)}
        if req else None,
        "stages": stage_rail(stage, events, execution),
        "analysis": ({"execution_id": analysis.id, "status": analysis.status, "workflow_stage": (
            wf if task.journey_state in (lifecycle.ANALYZING, lifecycle.PLANNING) else None), "error": analysis.error}
            if analysis is not None else None),
        "interpretation": interpretation, "plan": plan_out,
        "execution_request": ({"artifact_id": req_art.id, "plan_version": (req_doc or {}).get("plan_version"),
                               "status": (req_doc or {}).get("status")} if req_art is not None else None),
        "execution": (execution_json(env, execution, stage=stage, workflow_stage=wf if execution.status == "running" else None,
                                     repo_profile=repo_row.execution_profile if repo_row else None)
                      if execution is not None else None),
        "review": _review(events),
        "available_actions": available_actions(env, task, plan=plan, has_request=req_art is not None,
                                               execution=execution, verdict=verdict),
        "stale_after_seconds": STALE_AFTER_SECONDS})
    return out
