"""Backend adapter for the aurora agent-and-trust kernel (ADR-0008).

Rules enforced here:
  * Governed mode only. The only place an `Orchestrator` is built is `AgentKernel._orchestrator`, always with
    `governance=` and an `AgentRegistry(manifests=...)`; nothing in the API can select ungoverned execution.
  * Principals are minted only from the authenticated identity (`TenantContext.user` -> kind 'user'), a named
    service ('service'), or a registered agent id ('agent') - never from request bodies.
  * Kernel events (`AgentExecutionEvent`) are written to the hash-chained enterprise audit and the transactional
    outbox in the SAME transaction as the execution row.
  * Human approval of an agent result is an enterprise approval consumed with an exact binding (consume_approval);
    the aurora `TrustGate` (fail-closed, veto, producer != approver) decides on top of that evidence.
Only aurora's public modules are imported; aurora never imports backend.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Iterable

from sqlalchemy.orm import Session

from aurora.agent import Agent
from aurora.agent_contract import AgentExecutionEvent, AgentState, EventType, ExecutionLimits, IllegalTransitionError
from aurora.contracts import TaskSpec, TaskStatus
from aurora.execution_guard import ExecutionGuard, StaticRequesterPolicy
from aurora.orchestrator import GovernanceConfig, Orchestrator
from aurora.platform_registry import ManifestRegistry, RegistryError, load_catalog_manifests
from aurora.principals import Principal
from aurora.registry import AgentRegistry
from aurora.task_manager import InMemoryTaskManager
from aurora.tool_gateway import Tool, ToolGateway
from aurora.trust import TrustGate, VerificationRequest, Verdict, VerifierKind, VerifierResult

from app.enterprise_core import (
    CURRENT_POLICY_VERSION, TenantContext, append_audit_event, consume_approval,
    enqueue_outbox_event,
)
from app.kernel_stores import KernelStores, StoreConflictError, read_global_kill, read_tenant_kill
from app.metrics import record_tool_denial
from app.models import KernelAgentExecution, Task, now_utc
from app.problem import ProblemError, get_correlation_id

log = logging.getLogger("ai_business_os.agent_kernel")

APPROVE_OPERATION = "agent.result.approve"
APPROVE_TARGET = "agent_execution"
RUNNABLE_TASK_STATUSES = ("approved", "in_progress")
HUMAN_APPROVAL = "human_approval"
VERSION_MISMATCH_NOTE = (
    "The runtime agent version has no matching manifest version. Governed execution fails closed; align the "
    "agent and catalog versions - the check is intentionally not bypassed.")


# --- principals: minted only from authenticated identity -----------------------------------------------
def mint_user_principal(ctx: TenantContext) -> Principal:
    """The authenticated JWT user acting in this organization (kind is fixed to 'user')."""
    return Principal("user", str(ctx.user.id), str(ctx.organization_id))


def mint_service_principal(name: str, organization_id: int | None = None) -> Principal:
    """A backend worker/system identity; `name` must come from code/config, never from a request."""
    return Principal("service", name, None if organization_id is None else str(organization_id))


# --- event sink -----------------------------------------------------------------------------------------
class CollectingSink:
    def __init__(self) -> None:
        self.events: list[AgentExecutionEvent] = []

    def emit(self, event: AgentExecutionEvent) -> None:
        self.events.append(event)


# --- trust: consumed enterprise approval as human evidence -------------------------------------------------
@dataclass(frozen=True)
class ApprovalEvidence:
    approval_id: str
    operation: str
    status: str
    decided_by: int | None           # the grantor
    requested_by: int                # who asked for the approval
    consumed_by: int | None          # the consumer (= the approving user)
    approver_user_id: int
    artifact_digest: str
    producer_user_ids: frozenset[int] = frozenset()   # human producers of the run (its requester)


class HumanApprovalVerifier:
    """ALLOW only if the evidence is a granted, consumed enterprise approval for exactly this operation and digest,
    decided by a human who is NOT a producer of the result and NOT the consumer, and consumed by an approver who is
    not a producer either (two distinct humans, neither of whom produced the output). Everything else is DENY."""
    verifier_id = HUMAN_APPROVAL
    kind = VerifierKind.DETERMINISTIC  # evidence check; the gate needs at least one deterministic ALLOW

    def __init__(self, evidence: ApprovalEvidence) -> None:
        self._e = evidence

    async def verify(self, request: VerificationRequest) -> VerifierResult:
        e, reasons = self._e, []
        if e.operation != APPROVE_OPERATION:
            reasons.append("approval is for a different operation")
        if e.status != "granted":
            reasons.append("approval not granted")
        if e.decided_by is None:
            reasons.append("approval was not decided by a human")
        else:
            if e.decided_by == e.approver_user_id:
                reasons.append("grantor and approver must be different people")
            if e.decided_by in e.producer_user_ids:
                reasons.append("a producer of the result cannot grant its approval")
            if f"user:{e.decided_by}" in request.producer_principals:
                reasons.append("grantor is a producer of the result")
        if e.approver_user_id in e.producer_user_ids:
            reasons.append("a producer of the result cannot approve it")
        if e.consumed_by != e.approver_user_id or request.approver != f"user:{e.approver_user_id}":
            reasons.append("approval not consumed by the approving user")
        if e.artifact_digest != request.subject_digest:
            reasons.append("approval digest does not match subject")
        return VerifierResult(verifier_id=self.verifier_id, verdict=Verdict.DENY if reasons else Verdict.ALLOW,
                              reasons=tuple(reasons))


def execution_producer_user_ids(execution) -> frozenset[int]:
    """Human producers of an execution: the user that requested the run (agents are excluded by kind)."""
    if execution.requested_by_kind == "user" and str(execution.requested_by_id).isdigit():
        return frozenset({int(execution.requested_by_id)})
    return frozenset()


def check_result_grantor(db: Session, organization_id: int, approval_operation: str, target_id: str,
                         grantor_user_id: int) -> str | None:
    """Pre-check used when an approval for APPROVE_OPERATION is being granted: the producer of the execution may not
    be the grantor (I3B-1). Returns a reason or None."""
    if approval_operation != APPROVE_OPERATION or not str(target_id).isdigit():
        return None
    ex = db.get(KernelAgentExecution, int(target_id))
    if ex is None or ex.organization_id != organization_id:
        return None
    if grantor_user_id in execution_producer_user_ids(ex):
        return "the producer of the agent result cannot grant its approval"
    return None


@dataclass
class RunOutcome:
    status: str                      # succeeded | failed | blocked
    code: str | None
    error: str | None
    output_refs: list[str]
    trace_id: str
    agent_version: str
    events: list[AgentExecutionEvent] = field(default_factory=list)


def _code_for_block(error: str) -> str:
    if "NotExecutableError" in error:
        return "agent_not_active"
    if "outside manifest" in error:
        return "permissions_outside_manifest"
    if "unknown agent manifest" in error:
        return "agent_not_registered"
    return "agent_execution_refused"


# --- one long-lived guard per tenant (I3B-7): budget ledgers only work if the guard outlives the run -----------
_current_sink: contextvars.ContextVar["CollectingSink | None"] = contextvars.ContextVar("kernel_sink", default=None)
_current_principal: contextvars.ContextVar["Principal | None"] = contextvars.ContextVar("kernel_principal", default=None)


def _count_tool_denial(event: AgentExecutionEvent) -> None:
    """aurora_tool_denials_total from the ToolGateway/guard denial events (aurora is read-only; this is the backend
    hook: every guarded event passes this sink). Metrics must never break a run."""
    try:
        if event.type == EventType.TOOL_DENIED:
            record_tool_denial(event.detail.get("reason") or "tool_not_allowed")   # guard's manifest check has no reason
        elif event.type == EventType.INJECTION_BLOCKED:
            record_tool_denial("injection_blocked")
    except Exception:  # pragma: no cover
        pass


class _RoutingSink:
    """Sink of a long-lived guard: events go to the collector of the run in progress (per asyncio context)."""

    def emit(self, event: AgentExecutionEvent) -> None:
        _count_tool_denial(event)
        sink = _current_sink.get()
        if sink is not None:
            sink.emit(event)


def _requester_policy(req) -> bool:
    """Asserts exactly the authenticated principal of the run in progress, for exactly its tenant; no run context
    (or any other principal) means refused."""
    principal = _current_principal.get()
    if principal is None:
        return False
    return StaticRequesterPolicy({str(principal): {principal.tenant_id}})(req)


def tenant_limits_from_env() -> ExecutionLimits:
    """Tenant-wide step/cost cap shared by every task of a tenant (in process memory; see the increment-4 doc)."""
    return ExecutionLimits(max_steps=int(os.getenv("AURORA_TENANT_MAX_STEPS", "5000")),
                           cost_budget=float(os.getenv("AURORA_TENANT_COST_BUDGET", "1000")))


def kernel_task_id(organization_id: int | str, task_id: int) -> uuid.UUID:
    """Stable aurora task id per (tenant, backend task) so the per-task ledger sees every run of that task."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"aurora:{organization_id}:task:{task_id}")


_BLOCK_MESSAGES = {
    "agent_not_active": "The agent is not active and cannot run",
    "permissions_outside_manifest": "Requested permissions exceed the agent manifest",
    "agent_not_registered": "The agent has no registered manifest",
    "agent_version_mismatch": "The agent runtime version has no matching manifest",
    "kill_switch_active": "A kill switch is active; agent runs are stopped",
    "agent_execution_refused": "The governed execution was refused",
}


def _public_error(out: "RunOutcome") -> str | None:
    """What the API and audit may show (I2A-13): a generic message, the exception TYPE only, and the correlation id.
    The raw text (which can contain anything an agent or library put in an exception) goes to the server log."""
    if out.status == "succeeded" or not out.error:
        return None
    cid = get_correlation_id()
    log.warning("agent execution %s (%s) correlation_id=%s: %s", out.status, out.code, cid, out.error)
    if out.status == "blocked":
        return f"{_BLOCK_MESSAGES.get(out.code or '', _BLOCK_MESSAGES['agent_execution_refused'])}; correlation_id={cid}"
    name = out.error.split(":", 1)[0].strip()
    name = name if name.isidentifier() else "error"
    return f"Agent execution failed ({name}); correlation_id={cid}"


class AgentKernel:
    """Process-wide holder of the manifest registry and runtime agents; builds governed objects per tenant/run."""

    def __init__(self, manifests: ManifestRegistry, runtime_agents: Iterable[Agent] = (),
                 tools: Iterable[Tool] = (), stores: KernelStores | None = None) -> None:
        self.manifests = manifests
        self.stores = stores    # PostgreSQL-backed ports (pins, allow-lists, kill switches); None = in-memory
        self.agents = AgentRegistry(manifests=manifests)
        for a in runtime_agents:
            self.agents.register(a)
        self._tools = list(tools)
        self._gateways: dict[str, ToolGateway] = {}
        self._guards: dict[str, ExecutionGuard] = {}

    # per-tenant tool gateway: deny-by-default allow-list, kill switches
    def tool_gateway(self, organization_id: int) -> ToolGateway:
        key = str(organization_id)
        gw = self._gateways.get(key)
        if gw is None:
            gw = (ToolGateway() if self.stores is None else
                  ToolGateway(pins=self.stores.pins, allowlists=self.stores.allowlists,
                              kill_switches=self.stores.kill_switches))
            registrar = mint_service_principal("kernel-adapter")
            for t in self._tools:
                gw.register_tool(t, str(registrar))
            self._gateways[key] = gw
        return gw

    def set_tenant_tools(self, organization_id: int, tools: set[str], actor: Principal) -> None:
        self.tool_gateway(organization_id).set_tenant_allowlist(str(organization_id), set(tools), str(actor))

    # tenant kill switch in IN-MEMORY mode only (stores is None): state lives in this process's gateway. With
    # persistent stores the admin API writes kernel_kill_switches on the request session instead (kernel_stores).
    def memory_tenant_kill_active(self, organization_id: int) -> bool:
        return bool(self.tool_gateway(organization_id)._kill.is_tenant(str(organization_id)))  # read-only peek

    def memory_set_tenant_kill(self, organization_id: int, on: bool, actor: Principal, reason: str) -> bool:
        gw = self.tool_gateway(organization_id)
        previous = self.memory_tenant_kill_active(organization_id)
        (gw.kill_tenant if on else gw.resume_tenant)(str(organization_id), str(actor), reason)
        return previous

    def kill_switch_scope(self, db: Session, organization_id: int) -> str | None:
        """'global' or 'tenant' when a kill switch stops this tenant's runs; None otherwise.

        Run admission check: the ToolGateway only reads the switches when a tool is called, so without this a run
        that calls no tool would complete while the switch is on. Persistent mode reads the rows on the caller's
        RLS-scoped session (the same rows the admin API writes; the policy lets every tenant see the global row);
        process-memory mode reads the tenant gateway's store. A read error propagates: the run never starts."""
        org = str(organization_id)
        if self.stores is not None:
            if read_global_kill(db):
                return "global"
            return "tenant" if read_tenant_kill(db, org) else None
        kill = self.tool_gateway(organization_id)._kill   # read-only peek, as memory_tenant_kill_active
        if kill.is_global():
            return "global"
        return "tenant" if kill.is_tenant(org) else None

    def _guard(self, tenant: str) -> ExecutionGuard:
        """The tenant's single guard: per-task ledger + tenant-wide budget survive across runs (process lifetime)."""
        g = self._guards.get(tenant)
        if g is None:
            g = ExecutionGuard(self.manifests, sink=_RoutingSink(), require_requester_policy=True,
                               requester_policy=_requester_policy, per_task_ledger=True,
                               tenant_budgets={tenant: tenant_limits_from_env()})
            self._guards[tenant] = g
        return g

    def _orchestrator(self, principal: Principal, sink: CollectingSink) -> Orchestrator:
        tenant = principal.tenant_id
        # the requester policy asserts exactly the authenticated principal for exactly this tenant;
        # require_requester_policy makes the guard refuse every root request if a policy were ever missing
        guard = self._guard(tenant)
        gov = GovernanceConfig(guard=guard, tenant_id=tenant, project_id=f"org-{tenant}",
                               requested_by=str(principal))
        orch = Orchestrator(self.agents, InMemoryTaskManager(), governance=gov)
        if orch.governance is None or self.agents.manifests is not self.manifests:  # pragma: no cover
            raise RuntimeError("ungoverned orchestrator refused")
        return orch

    def precheck(self, agent_id: str) -> tuple[str, str] | None:
        """(code, detail) when the agent can never run governed; None otherwise. Fails closed, never relaxes."""
        if agent_id not in self.agents.list_agents():
            return ("agent_not_found", "Unknown agent")
        agent = self.agents.get(agent_id)
        versions = [v for (i, v) in self.manifests.list_manifests() if i == agent_id]
        if versions and agent.version not in versions:
            return ("agent_version_mismatch", f"Agent runtime version {agent.version} has no manifest "
                    f"(manifests: {', '.join(versions)}). {VERSION_MISMATCH_NOTE}")
        return None

    async def run(self, principal: Principal, spec: TaskSpec) -> RunOutcome:
        sink = CollectingSink()
        orch = self._orchestrator(principal, sink)
        tok_s, tok_p = _current_sink.set(sink), _current_principal.set(principal)
        try:
            record = await orch.execute(spec)
        finally:
            _current_sink.reset(tok_s)
            _current_principal.reset(tok_p)
        agent = self.agents.get(spec.assigned_agent)
        trace = next((e.trace_id for e in sink.events), "")
        if record.status == TaskStatus.BLOCKED:
            err = record.error or "refused"
            return RunOutcome("blocked", _code_for_block(err), err, [], trace, agent.version, sink.events)
        status = "succeeded" if record.status == TaskStatus.SUCCEEDED else "failed"
        return RunOutcome(status, None if status == "succeeded" else "agent_execution_failed", record.error,
                          list(record.output_refs), trace, agent.version, sink.events)

    def evaluate_approval(self, principal: Principal, producers: tuple[str, ...], digest: str,
                          evidence: ApprovalEvidence):
        gate = TrustGate([HumanApprovalVerifier(evidence)], required={HUMAN_APPROVAL})
        req = VerificationRequest(subject_digest=digest, subject_kind="agent_execution_result",
                                  tenant_id=principal.tenant_id, policy_version=CURRENT_POLICY_VERSION,
                                  producer_principals=producers, approver=str(principal))
        return asyncio.run(gate.evaluate(req))


# --- default kernel -------------------------------------------------------------------------------------------
_kernel: AgentKernel | None = None


def default_kernel_stores() -> KernelStores | None:
    """PostgreSQL-backed kernel state when the backend runs on PostgreSQL (AURORA_KERNEL_STORE=auto, the default);
    'memory' forces the in-memory defaults, 'postgres' requires PostgreSQL. SQLite (dev/tests) stays in memory."""
    mode = os.getenv("AURORA_KERNEL_STORE", "auto").strip().lower()
    if mode not in {"auto", "memory", "postgres"}:
        raise RuntimeError("AURORA_KERNEL_STORE must be auto, memory or postgres")
    if mode == "memory":
        return None
    from app.db import SessionLocal, engine
    if engine.dialect.name != "postgresql":
        if mode == "postgres":
            raise RuntimeError("AURORA_KERNEL_STORE=postgres requires a PostgreSQL DATABASE_URL")
        return None
    return KernelStores(SessionLocal)


_BOOTSTRAP_STEPS = ((AgentState.REGISTERED, "validate", AgentState.VALIDATED),
                    (AgentState.VALIDATED, "approve", AgentState.APPROVED),
                    (AgentState.APPROVED, "activate", AgentState.ACTIVE))


def bootstrap_catalog(manifests: ManifestRegistry, path: str) -> None:
    """Idempotent catalog load for a persistent registry: register what is missing and advance only manifests that
    are still before ACTIVE. ACTIVE/SUSPENDED/DEPRECATED records are never touched (an operator's suspension or
    deprecation survives a restart). Two workers starting at once converge: a lost CAS race is re-read."""
    registrar, approver = str(mint_service_principal("catalog-registrar")), str(mint_service_principal("catalog-approver"))
    for m in load_catalog_manifests(path):
        for _ in range(4):
            try:
                try:
                    state = manifests.state(m.id, m.version)
                except LookupError:
                    manifests.register(m, registrar)
                    state = AgentState.REGISTERED
                step = next((s for s in _BOOTSTRAP_STEPS if s[0] == state), None)
                while step is not None:
                    getattr(manifests, step[1])(m.id, m.version, approver)
                    step = next((s for s in _BOOTSTRAP_STEPS if s[0] == step[2]), None)
                break
            except (StoreConflictError, RegistryError, IllegalTransitionError):   # another worker moved it first: re-read and re-evaluate
                continue


def build_default_kernel() -> AgentKernel:
    """Runtime agents from aurora's catalog implementations. Manifests are loaded only when the operator sets
    AURORA_AGENT_CATALOG (path to agent_catalog.json); registration/approval then use two distinct service
    principals (separation of duties). Without it no agent is ACTIVE and every run is refused (fail closed).
    On PostgreSQL the manifest registry, grants, kill switches, pins and tenant allow-lists are persistent."""
    from aurora.agents import build_default_agents
    stores = default_kernel_stores()
    manifests = ManifestRegistry() if stores is None else ManifestRegistry(stores.manifests, stores.grants)
    path = os.getenv("AURORA_AGENT_CATALOG")
    if path:
        bootstrap_catalog(manifests, path)
    return AgentKernel(manifests, build_default_agents(), stores=stores)


def get_agent_kernel() -> AgentKernel:
    global _kernel
    if _kernel is None:
        _kernel = build_default_kernel()
    return _kernel


# --- persistence: execution row + audit + outbox, one transaction ---------------------------------------------
def execution_json(r: KernelAgentExecution) -> dict:
    return {"id": r.id, "organization_id": r.organization_id, "task_id": r.task_id, "agent_id": r.agent_id,
            "agent_version": r.agent_version, "status": r.status, "error": r.error,
            "output_refs": json.loads(r.output_refs or "[]"), "result_digest": r.result_digest,
            "trace_id": r.trace_id, "requested_by": f"{r.requested_by_kind}:{r.requested_by_id}",
            "approved_by_user_id": r.approved_by_user_id, "approval_id": r.approval_id,
            "approved_at": r.approved_at.isoformat() if r.approved_at else None,
            "created_at": r.created_at.isoformat(), "completed_at": r.completed_at.isoformat() if r.completed_at else None}


def _digest(r: KernelAgentExecution) -> str:
    blob = json.dumps({"id": r.id, "agent_id": r.agent_id, "agent_version": r.agent_version, "task_id": r.task_id,
                       "trace_id": r.trace_id, "status": r.status, "output_refs": json.loads(r.output_refs),
                       "error": r.error}, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(blob.encode()).hexdigest()


def execute_agent_on_task(db: Session, kernel: AgentKernel, ctx: TenantContext, task: Task, agent_id: str,
                          permissions: list[str], payload: dict) -> KernelAgentExecution:
    """Run (inline) a governed agent on a task. Caller commits; the row, audit events and outbox events are staged
    in the caller's transaction. Raises ProblemError only for pre-run refusals (nothing staged)."""
    started = time.perf_counter()
    problem = kernel.precheck(agent_id)
    principal = mint_user_principal(ctx)
    pre = None
    if problem is not None and problem[0] == "agent_not_found":
        raise ProblemError(404, problem[0], problem[1])
    if problem is None:
        scope = kernel.kill_switch_scope(db, ctx.organization_id)
        if scope is not None:
            problem = ("kill_switch_active", f"{scope} kill switch active")
    row = KernelAgentExecution(
        organization_id=ctx.organization_id, task_id=task.id, agent_id=agent_id, status="running",
        requested_by_kind=principal.kind, requested_by_id=principal.id)
    db.add(row)
    db.flush()
    if problem is not None:
        pre = RunOutcome("blocked", problem[0], problem[1], [], "", "", [])
    else:
        spec = TaskSpec(task_id=kernel_task_id(ctx.organization_id, task.id), name=task.title[:160], assigned_agent=agent_id, input_refs=[f"task:{task.id}"],
                        permissions=list(permissions), constraints={"payload": payload})
        try:
            pre = asyncio.run(kernel.run(principal, spec))
        except (Exception, asyncio.CancelledError, SystemExit) as exc:  # infra failure/agent abort: record, no leak
            pre = RunOutcome("failed", "kernel_error", type(exc).__name__, [], "", "", [])
    out = pre
    out.error = _public_error(out)
    row.status, row.error = out.status, out.error
    row.output_refs = json.dumps(out.output_refs)
    row.trace_id, row.agent_version, row.completed_at = out.trace_id, out.agent_version, now_utc()
    row.result_digest = _digest(row)
    actor = ctx.user.id
    saw_refused = False
    for ev in out.events:
        saw_refused = saw_refused or ev.type == EventType.REFUSED
        append_audit_event(db, ctx.organization_id, actor, f"agent.{ev.type.value}", "agent_execution", row.id,
                           {"event_id": ev.event_id, "trace_id": ev.trace_id, "agent_id": ev.agent_id,
                            "kernel_task_id": ev.task_id, "detail": ev.detail})
    if out.status == "blocked" and not saw_refused:  # orchestrator-level refusals emit no kernel event
        append_audit_event(db, ctx.organization_id, actor, "agent.execution.refused", "agent_execution", row.id,
                           {"agent_id": agent_id, "code": out.code, "reason": out.error})
    base = {"execution_id": row.id, "organization_id": ctx.organization_id, "task_id": task.id,
            "agent_id": agent_id, "agent_version": row.agent_version, "trace_id": row.trace_id,
            "requested_by": str(principal)}
    if any(e.type == EventType.STARTED for e in out.events):
        enqueue_outbox_event(db, ctx.organization_id, "aurora.agent.execution.started.v1", "agent_execution",
                             row.id, base)
    enqueue_outbox_event(db, ctx.organization_id, "aurora.agent.execution.completed.v1", "agent_execution", row.id,
                         {**base, "status": out.status, "code": out.code, "result_digest": row.result_digest})
    db.flush()
    row._outcome = out  # transient, for the API layer
    row._duration_seconds = time.perf_counter() - started   # transient: the API records metrics after commit
    return row


def approve_execution_result(db: Session, kernel: AgentKernel, ctx: TenantContext, execution: KernelAgentExecution,
                             approval_id: str, approver: Principal | None = None) -> KernelAgentExecution:
    """Consume an enterprise approval (exact binding) as human evidence and let the TrustGate decide.
    `approver` defaults to the authenticated user; passing an agent principal is refused (self-approval)."""
    approver = approver or mint_user_principal(ctx)
    if approver.kind == "agent":
        append_audit_event(db, ctx.organization_id, ctx.user.id, "agent.result_approval_denied", "agent_execution",
                           execution.id, {"reasons": ["approver must be a non-agent principal"]})
        db.commit()
        raise ProblemError(403, "self_approval_forbidden", "Agents cannot approve agent output")
    if execution.status != "succeeded" or execution.approved_at is not None:
        raise ProblemError(409, "execution_not_approvable", f"Execution is {execution.status}"
                           + (" and already approved" if execution.approved_at else ""))
    binding = {"operation": APPROVE_OPERATION, "target_type": APPROVE_TARGET, "target_id": str(execution.id),
               "artifact_digest": execution.result_digest, "policy_version": CURRENT_POLICY_VERSION}
    approval = consume_approval(db, ctx.organization_id, ctx.user.id, approval_id, binding)  # 404/409 + audit
    evidence = ApprovalEvidence(approval.id, approval.operation, approval.status, approval.decided_by,
                                approval.requested_by, approval.consumed_by, ctx.user.id, approval.artifact_digest,
                                execution_producer_user_ids(execution))
    producers = (f"agent:{execution.agent_id}", f"{execution.requested_by_kind}:{execution.requested_by_id}")
    decision = kernel.evaluate_approval(approver, producers, execution.result_digest, evidence)
    if not decision.allowed:
        db.rollback()  # the approval is NOT burned by a denied attempt
        append_audit_event(db, ctx.organization_id, ctx.user.id, "agent.result_approval_denied", "agent_execution",
                           execution.id, {"reasons": list(decision.reasons), "approval_id": approval_id})
        db.commit()
        raise ProblemError(403, "trust_gate_denied", "Trust gate denied approval: " + "; ".join(decision.reasons))
    execution.approved_by_user_id, execution.approval_id, execution.approved_at = ctx.user.id, approval.id, now_utc()
    append_audit_event(db, ctx.organization_id, ctx.user.id, "agent.execution.result_approved", "agent_execution",
                       execution.id, {"approval_id": approval.id, "result_digest": execution.result_digest})
    enqueue_outbox_event(db, ctx.organization_id, "aurora.agent.execution.approved.v1", "agent_execution",
                         execution.id, {"execution_id": execution.id, "approval_id": approval.id,
                                        "approved_by": str(approver), "result_digest": execution.result_digest})
    db.flush()
    return execution
