"""Defensive SOC playbook on the durable workflow engine (Phase 6).

observe -> triage -> propose containment -> human approval (signal, durable timer) ->
contain (via ToolGateway, which verifies authorization + autonomy + approval) -> verify.
Reuses ``workflow.py`` and the approval rules of ``task_workflow`` (non-agent approver, not the
requester, bound to the proposal digest). Every tool call goes through ``ExecutionGuard.run`` +
``ToolGateway.call``; the playbook never bypasses the gateway. Result ``status``:
contained | unverified | no_action | rejected | failed.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from .agent_contract import AgentExecutionContext, AgentRequest, ExecutionLimits, ResultStatus
from .execution_guard import ExecutionGuard, GuardSession
from .soc_incident import IncidentManager, IncidentState
from .soc_policy import ContainmentApprovals, approval_digest
from .task_workflow import _approval_problem
from .taint import Provenance, user
from .tool_gateway import ToolGateway
from .workflow import ActivityError, ActivityFn, NonRetryableError, RetryPolicy, WorkflowContext

WORKFLOW_NAME = "soc_playbook_v1"
APPROVAL_SIGNAL = "containment_approval"
SYSTEM = "system:soc-playbook"


def soc_playbook_workflow(ctx: WorkflowContext, inp: dict):
    """Input: tenant_id, project_id, incident_id, asset_id, authorization_ref, agent_id,
    agent_version, requested_by, observe_tool, triage_tool, contain_tool, verify_tool,
    approval_timeout_seconds, approval_ttl_seconds, policy_version."""
    stage = "observe"
    try:
        yield ctx.activity("observe", inp, retry=RetryPolicy(max_attempts=2))
        stage = "triage"
        tri = yield ctx.activity("triage", inp, retry=RetryPolicy(max_attempts=2))
    except ActivityError as exc:
        return {"status": "failed", "stage": stage, "error": exc.error}
    if not tri.get("malicious"):
        yield ctx.activity("audit", {"tenant_id": inp["tenant_id"], "incident_id": inp["incident_id"], "event": "no_action"})
        return {"status": "no_action"}

    digest = approval_digest(inp["tenant_id"], inp["contain_tool"], inp["asset_id"])
    yield ctx.activity("propose", {**inp, "digest": digest})
    deadline = ctx.now() + timedelta(seconds=inp["approval_timeout_seconds"])
    reason, approver = "approval_expired", None
    while True:
        remaining = (deadline - ctx.now()).total_seconds()
        if remaining <= 0:
            break
        sig = yield ctx.wait_signal(APPROVAL_SIGNAL, remaining)
        if sig is None or ctx.now() > deadline:
            break
        problem = _approval_problem(sig, inp["agent_id"], inp["requested_by"], digest)
        if problem:
            yield ctx.activity("audit", {"tenant_id": inp["tenant_id"], "incident_id": inp["incident_id"],
                                         "event": "approval_refused", "reason": problem})
            continue
        if sig["decision"] == "reject":
            reason = "rejected_by_approver"
        else:
            approver = sig["approver"]
        break
    if approver is None:
        yield ctx.activity("audit", {"tenant_id": inp["tenant_id"], "incident_id": inp["incident_id"], "event": reason})
        return {"status": "rejected", "reason": reason}
    try:
        appr = yield ctx.activity("record_approval", {**inp, "digest": digest,
                                                      "approver": approver})
        yield ctx.activity("contain", {**inp, "approval_ref": appr["approval_ref"]},
                           retry=RetryPolicy(max_attempts=1))    # approval is single use
    except ActivityError as exc:
        return {"status": "failed", "stage": "contain", "error": exc.error}
    try:
        ver = yield ctx.activity("verify", inp, retry=RetryPolicy(max_attempts=2))
    except ActivityError as exc:
        return {"status": "failed", "stage": "verify", "error": exc.error}
    return {"status": "contained" if ver["contained"] else "unverified", "approved_by": approver}


@dataclass
class SocPlaybookDeps:
    guard: ExecutionGuard
    gateway: ToolGateway
    approvals: ContainmentApprovals
    incidents: IncidentManager
    approval_ttl_seconds: float = 3600.0


class _OneToolRuntime:
    def __init__(self, gateway: ToolGateway, tool: str, args: dict) -> None:
        self._gw, self._tool, self._args = gateway, tool, args

    def execute(self, request: AgentRequest, session: GuardSession) -> dict[str, Any]:
        out = self._gw.call(session, self._tool, {k: user(v) for k, v in self._args.items()},
                            selected_by=Provenance.USER)
        return {"tool_result": out.value}


def build_soc_activities(deps: SocPlaybookDeps) -> dict[str, ActivityFn]:
    def call(i: dict, key: str, tool: str, **extra: Any) -> dict:
        ctx = AgentExecutionContext(
            tenant_id=i["tenant_id"], project_id=i["project_id"], task_id=i["incident_id"],
            trace_id=key.replace(":", "-"), sandbox_id="soc", policy_version=i["policy_version"],
            agent_version=i["agent_version"], model_version="n/a", allowed_tools=[tool],
            limits=ExecutionLimits(max_steps=20))
        args = {"asset_id": i["asset_id"], "authorization_ref": i["authorization_ref"], **extra}
        res = deps.guard.run(AgentRequest(agent_id=i["agent_id"], requested_by=i["requested_by"],
                                          input={}, context=ctx),
                             _OneToolRuntime(deps.gateway, tool, args))
        if res.status != ResultStatus.SUCCEEDED:
            raise NonRetryableError(res.error.code if res.error else "tool_failed")
        return res.output["tool_result"]

    def observe(i: dict, key: str) -> dict:
        return {"observed": call(i, key, i["observe_tool"])}

    def triage(i: dict, key: str) -> dict:
        out = call(i, key, i["triage_tool"])
        inc = deps.incidents.get(i["tenant_id"], i["incident_id"])
        if inc is not None and inc.state == IncidentState.OPEN:
            deps.incidents.transition(i["tenant_id"], i["incident_id"], IncidentState.TRIAGED,
                                      SYSTEM, verdict=bool(out.get("malicious")))
        return {"malicious": bool(out.get("malicious"))}

    def propose(i: dict, key: str) -> dict:
        deps.incidents.note(i["tenant_id"], i["incident_id"], SYSTEM,
                            event="containment_proposed", tool=i["contain_tool"],
                            asset_id=i["asset_id"], digest=i["digest"])
        return {"proposed": True}

    def record_approval(i: dict, key: str) -> dict:
        aid = deps.approvals.grant(i["tenant_id"], i["digest"], i["approver"],
                                   deps.approval_ttl_seconds, approval_id="appr-" + key.replace(":", "-"))
        return {"approval_ref": aid}

    def contain(i: dict, key: str) -> dict:
        out = call(i, key, i["contain_tool"], approval_ref=i["approval_ref"])
        return {"contained": out}

    def verify(i: dict, key: str) -> dict:
        out = call(i, key, i["verify_tool"])
        ok = bool(out.get("contained"))
        if ok:
            inc = deps.incidents.get(i["tenant_id"], i["incident_id"])
            if inc is not None and inc.state == IncidentState.TRIAGED:
                deps.incidents.transition(i["tenant_id"], i["incident_id"],
                                          IncidentState.CONTAINED, SYSTEM)
        else:
            deps.incidents.note(i["tenant_id"], i["incident_id"], SYSTEM,
                                event="containment_unverified")
        return {"contained": ok}

    def audit(i: dict, key: str) -> dict:
        deps.incidents.note(i["tenant_id"], i["incident_id"], SYSTEM,
                            **{k: v for k, v in i.items() if k not in ("incident_id", "tenant_id")})
        return {"audited": True}

    return {"observe": observe, "triage": triage, "propose": propose,
            "record_approval": record_approval, "contain": contain, "verify": verify,
            "audit": audit}


SOC_WORKFLOWS = {WORKFLOW_NAME: soc_playbook_workflow}
