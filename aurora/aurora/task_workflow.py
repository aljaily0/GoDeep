"""First durable workflow: task -> agent run -> verification -> human approval -> complete.

Reuses the existing kernel (does not duplicate it):
  * agent run      : ``ExecutionGuard.run`` + ``ToolGateway.call`` (kill switch, allow-lists,
                     pins, taint, budgets all enforced there; the engine also checks the kill
                     switch before every step),
  * verification   : ``TrustGate.evaluate_sync`` (unanimous ALLOW; any DENY is a veto),
  * completion     : ``TrustGate.consume_decision`` on a ``DecisionLedgerStore`` (single use,
                     fail closed) so a verified decision can complete exactly one workflow,
  * approver rules : ``principals.is_agent_principal`` / ``normalize_principal``.
Outcomes (workflow result ``status``): completed | vetoed | rejected | failed. Every
non-completed outcome after the agent produced output runs the registered compensation(s) in
reverse order. The workflow function below is deterministic: no clock, randomness or I/O.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable

from .agent_contract import AgentExecutionContext, AgentRequest, ExecutionLimits, ResultStatus
from .execution_guard import ExecutionGuard, GuardSession
from .ports import DecisionLedgerStore
from .principals import is_agent_principal, normalize_principal
from .taint import Provenance, user
from .tool_gateway import ToolGateway
from .trust import ConsumeResult, GateDecision, TrustGate, VerificationRequest
from .workflow import (
    ActivityError, ActivityFn, NonRetryableError, RetryPolicy, WorkflowContext, _canon,
)

WORKFLOW_NAME = "task_approval_v1"
APPROVAL_SIGNAL = "approval"


def _compensate(ctx: WorkflowContext, comps: list[tuple[str, dict]]):
    """Saga: run compensations in reverse; return the names that failed."""
    failed: list[str] = []
    for name, data in reversed(comps):
        try:
            yield ctx.activity("compensate", {"name": name, **data},
                               retry=RetryPolicy(max_attempts=5))
        except ActivityError:
            failed.append(name)
    return failed


def _approval_problem(sig: dict, agent_id: str, requested_by: str, digest: str) -> str | None:
    approver, decision = sig.get("approver"), sig.get("decision")
    if not isinstance(approver, str) or not approver.strip():
        return "approver missing"
    if is_agent_principal(approver, [agent_id]):
        return "approver must be a non-agent principal"
    if normalize_principal(approver) == normalize_principal(requested_by):
        return "requester cannot approve their own task"
    if decision not in ("approve", "reject"):
        return "decision must be approve or reject"
    if sig.get("subject_digest") != digest:
        return "approval does not bind the verified artifact digest"
    return None


def task_approval_workflow(ctx: WorkflowContext, inp: dict):
    """Input: tenant_id, project_id, task_id, agent_id, agent_version, requested_by, tool,
    tool_args, approval_timeout_seconds, policy_version."""
    comps: list[tuple[str, dict]] = []
    stage = "run_agent"
    try:
        run = yield ctx.activity("run_agent", inp, retry=RetryPolicy(max_attempts=2))
        comps.append(("revert_agent_output", {"task_id": inp["task_id"],
                                              "digest": run["digest"]}))
        stage = "verify"
        ver = yield ctx.activity("verify", {**inp, "digest": run["digest"]})
    except ActivityError as exc:
        failed = yield from _compensate(ctx, comps)
        return {"status": "failed", "stage": stage, "error": exc.error,
                "compensation_failed": failed}
    if not ver["allowed"]:
        failed = yield from _compensate(ctx, comps)
        return {"status": "vetoed", "reasons": ver["reasons"], "compensation_failed": failed}

    deadline = ctx.now() + timedelta(seconds=inp["approval_timeout_seconds"])
    reason = "approval_expired"
    approved_by = None
    while True:
        remaining = (deadline - ctx.now()).total_seconds()
        if remaining <= 0:
            break
        sig = yield ctx.wait_signal(APPROVAL_SIGNAL, remaining)
        if sig is None or ctx.now() > deadline:        # durable timer fired / late signal
            break
        problem = _approval_problem(sig, inp["agent_id"], inp["requested_by"], run["digest"])
        if problem:                                    # recorded, ignored, keep waiting
            yield ctx.activity("audit", {"event": "approval_refused", "reason": problem,
                                         "task_id": inp["task_id"]})
            continue
        if sig["decision"] == "reject":
            reason, approved_by = "rejected_by_approver", None
        else:
            reason, approved_by = "", sig["approver"]
        break
    if approved_by is None:
        failed = yield from _compensate(ctx, comps)
        return {"status": "rejected", "reason": reason, "compensation_failed": failed}
    try:
        yield ctx.activity("complete", {"task_id": inp["task_id"], "decision": ver["decision"],
                                        "approved_by": approved_by},
                           retry=RetryPolicy(max_attempts=1))
    except ActivityError as exc:
        failed = yield from _compensate(ctx, comps)
        return {"status": "failed", "stage": "complete", "error": exc.error,
                "compensation_failed": failed}
    return {"status": "completed", "approved_by": approved_by, "digest": run["digest"]}


@dataclass
class TaskWorkflowDeps:
    guard: ExecutionGuard
    gateway: ToolGateway
    gate: TrustGate
    ledger: DecisionLedgerStore
    compensator: Callable[[str, dict], None]     # must be idempotent; called with the saga name
    audit: Callable[[dict], None] = lambda _e: None
    decision_max_age_seconds: float = 3600.0     # must cover the approval window


class _ToolRuntime:
    def __init__(self, gateway: ToolGateway, tool: str, args: dict) -> None:
        self._gw, self._tool, self._args = gateway, tool, args

    def execute(self, request: AgentRequest, session: GuardSession) -> dict[str, Any]:
        out = self._gw.call(session, self._tool, {k: user(v) for k, v in self._args.items()},
                            selected_by=Provenance.USER)
        return {"tool_result": out.value}


def build_task_activities(deps: TaskWorkflowDeps) -> dict[str, ActivityFn]:
    def run_agent(i: dict, key: str) -> dict:
        ctx = AgentExecutionContext(
            tenant_id=i["tenant_id"], project_id=i["project_id"], task_id=i["task_id"],
            trace_id=key.replace(":", "-"), sandbox_id="workflow", policy_version=i["policy_version"],
            agent_version=i["agent_version"], model_version="n/a", allowed_tools=[i["tool"]],
            limits=ExecutionLimits(max_steps=10))
        req = AgentRequest(agent_id=i["agent_id"], requested_by=i["requested_by"],
                           input={}, context=ctx)
        res = deps.guard.run(req, _ToolRuntime(deps.gateway, i["tool"], i["tool_args"]))
        if res.status != ResultStatus.SUCCEEDED:
            raise NonRetryableError(res.error.code if res.error else "agent_failed")
        digest = "sha256:" + hashlib.sha256(_canon(res.output).encode()).hexdigest()
        return {"digest": digest}

    def verify(i: dict, key: str) -> dict:
        d = deps.gate.evaluate_sync(VerificationRequest(
            subject_digest=i["digest"], subject_kind="agent_output", tenant_id=i["tenant_id"],
            policy_version=i["policy_version"], producer_principals=(f"agent:{i['agent_id']}",)))
        return {"allowed": d.allowed, "reasons": list(d.reasons),
                "decision": d.model_dump_json()}

    def complete(i: dict, key: str) -> dict:
        decision = GateDecision.model_validate_json(i["decision"])
        res = deps.gate.consume_decision(decision, deps.ledger, deps.decision_max_age_seconds)
        if res != ConsumeResult.CONSUMED:              # replayed / expired / invalid: fail closed
            raise NonRetryableError(f"decision_{res.value}")
        return {"completed": True}

    def compensate(i: dict, key: str) -> dict:
        deps.compensator(i["name"], i)
        return {"compensated": i["name"]}

    def audit(i: dict, key: str) -> dict:
        deps.audit(i)
        return {"audited": True}

    return {"run_agent": run_agent, "verify": verify, "complete": complete,
            "compensate": compensate, "audit": audit}


TASK_WORKFLOWS = {WORKFLOW_NAME: task_approval_workflow}
