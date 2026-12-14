"""Execution guard: enforces lifecycle, allowed_tools, budgets, depth; emits events.

No LLM / network. ``WorkflowEngine`` and ``AgentRuntime`` are the seams where
LangGraph / Temporal will plug in later (not implemented here).
"""
from __future__ import annotations

import math
import time
from typing import Any, Callable, Iterable, Protocol

from .agent_contract import (
    AgentError, AgentExecutionContext, AgentExecutionEvent, AgentManifest, AgentRequest,
    AgentResult, AutonomyLevel, EventType, ExecutionLimits, FailureMode, ResultStatus,
    ResultUsage,
)
from .ports import EventSink, ListEventSink   # noqa: F401  (re-exported: public import path)
from .principals import is_agent_principal, normalize_principal
from .platform_registry import ManifestRegistry, NotExecutableError, RegistryError


class GuardViolation(Exception):
    code = "guard_violation"
    failure_mode: FailureMode = FailureMode.POLICY_VIOLATION


class ToolNotAllowed(GuardViolation):
    code = "tool_not_allowed"


class BudgetExceeded(GuardViolation):
    code = "budget_exceeded"
    failure_mode = FailureMode.RESOURCE_EXHAUSTED


class DepthExceeded(GuardViolation):
    code = "depth_exceeded"
    failure_mode = FailureMode.RESOURCE_EXHAUSTED


class ContextViolation(GuardViolation):
    code = "context_violation"


class AutonomyExceeded(GuardViolation):
    code = "autonomy_exceeded"


class SelfApprovalError(GuardViolation):
    code = "self_approval"


class EmitForbidden(GuardViolation):
    code = "emit_forbidden"


class StaticRequesterPolicy:
    """Reference ``requester_policy`` for embedding applications.

    ``allowed`` maps an authenticated requester principal to the tenants it may act for, e.g.
    ``{"user:alice": {"tenant-1"}, "system:scheduler": {"*"}}``. A root request passes only if
    its ``requested_by`` (normalised) is listed, is not an agent principal, and its
    ``context.tenant_id`` is in that principal's set (or ``"*"``). The embedding application
    (the backend) MUST build this from its authenticated session: aurora cannot verify who the
    caller is, it can only enforce what the application asserts. Alternatively pass any
    ``Callable[[AgentRequest], bool]`` (e.g. one that consults the request's auth context)."""

    def __init__(self, allowed: "dict[str, set[str] | frozenset[str]]") -> None:
        self._allowed = {normalize_principal(k): frozenset(v) for k, v in allowed.items()}

    def __call__(self, req: AgentRequest) -> bool:
        who = req.requested_by
        if is_agent_principal(who):
            return False
        tenants = self._allowed.get(normalize_principal(who))
        return tenants is not None and (req.context.tenant_id in tenants or "*" in tenants)


class AgentRuntime(Protocol):
    """Plug point for the thing that actually runs an agent (future LangGraph node etc.)."""
    def execute(self, request: AgentRequest, session: "GuardSession") -> dict[str, Any]: ...


class WorkflowEngine(Protocol):
    """Plug point for durable orchestration (future Temporal / LangGraph)."""
    def start(self, request: AgentRequest) -> str: ...


# Event types and the failure mode the guard can determine mechanically for them.
_EVENT_FAILURE_MODE: dict[EventType, FailureMode] = {
    EventType.BUDGET_EXCEEDED: FailureMode.RESOURCE_EXHAUSTED,
    EventType.TOOL_DENIED: FailureMode.POLICY_VIOLATION,
    EventType.REFUSED: FailureMode.POLICY_VIOLATION,
    EventType.AUTONOMY_EXCEEDED: FailureMode.POLICY_VIOLATION,
    EventType.INJECTION_BLOCKED: FailureMode.INJECTION_BLOCKED,
    EventType.TOOL_FAILED: FailureMode.RUNTIME_ERROR,
}
_CODE_FAILURE_MODE: dict[str, FailureMode] = {
    "budget_exceeded": FailureMode.RESOURCE_EXHAUSTED,
    "depth_exceeded": FailureMode.RESOURCE_EXHAUSTED,
    "runtime_error": FailureMode.RUNTIME_ERROR,
    "tool_failed": FailureMode.RUNTIME_ERROR,
    "injection_blocked": FailureMode.INJECTION_BLOCKED,
}


def failure_mode_for_code(code: str) -> FailureMode:
    return _CODE_FAILURE_MODE.get(code, FailureMode.POLICY_VIOLATION
                                  if code.startswith(("tool_", "kill", "context", "autonomy",
                                                      "self_", "emit_", "guard_"))
                                  else FailureMode.RUNTIME_ERROR)


def _valid_cost(cost: Any) -> float:
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        raise ValueError("cost must be a number")
    if not math.isfinite(cost) or cost < 0:
        raise ValueError("cost must be finite and non-negative")
    return float(cost)


class _Account:
    """Guard-level spend ledger shared by every root session of the same task / tenant, so
    re-minting root requests cannot reset the budget (A7)."""
    def __init__(self, max_steps: int, cost_budget: float, label: str) -> None:
        self.max_steps, self.cost_budget, self.label = max_steps, cost_budget, label
        self.steps = 0
        self.cost = 0.0


class GuardSession:
    """One authorized run. Spend is aggregated up the parent chain, so a child's steps/cost
    count against every ancestor's budget (fan-out cannot multiply a budget)."""

    def __init__(self, request: AgentRequest, manifest: AgentManifest, limits: ExecutionLimits,
                 allowed: frozenset[str], sink: EventSink, clock: Callable[[], float],
                 guard: "ExecutionGuard | None" = None,
                 parent: "GuardSession | None" = None) -> None:
        self._request, self._manifest, self._limits = request, manifest, limits
        self._allowed, self._sink, self._clock = allowed, sink, clock
        self._guard, self._parent = guard, parent
        self._started = clock()
        self._steps = 0
        self._cost = 0.0
        self._depth = request.context.depth
        self._accounts: list[_Account] = []

    # Read-only views (I2A-3): the runtime that holds a session cannot reset spend, widen the
    # tool set or detach the parent chain by assignment. (Deliberate use of ``object.__setattr__``
    # or private names by in-process code is out of scope; real isolation is a process boundary.)
    request = property(lambda self: self._request)
    manifest = property(lambda self: self._manifest)
    limits = property(lambda self: self._limits)
    allowed = property(lambda self: self._allowed)
    parent = property(lambda self: self._parent)
    steps = property(lambda self: self._steps)
    cost = property(lambda self: self._cost)
    depth = property(lambda self: self._depth)

    def _chain(self):
        s: GuardSession | None = self
        while s is not None:
            yield s
            s = s._parent

    def emit(self, type_: EventType, **detail: Any) -> None:
        """Guarded emission for code that holds the session (i.e. agents): only
        ``EventType.AGENT_NOTE`` is allowed, so an agent cannot forge started/completed/
        tool.*/budget/kill-switch/injection events. Trusted in-package components
        (orchestrator, ToolGateway) use ``_emit``. (Python cannot hide ``_emit`` from
        deliberately malicious in-process code; this blocks accidental/prompted misuse and
        keeps the audit trail honest. Real isolation needs the process/container boundary.)"""
        if type_ != EventType.AGENT_NOTE:
            raise EmitForbidden(f"agents may only emit {EventType.AGENT_NOTE.value}")
        self._emit(type_, **detail)

    def _emit(self, type_: EventType, **detail: Any) -> None:
        c = self.request.context
        mode = detail.pop("failure_mode", None) or _EVENT_FAILURE_MODE.get(type_)
        self._sink.emit(AgentExecutionEvent(
            type=type_, tenant_id=c.tenant_id, project_id=c.project_id, task_id=c.task_id,
            trace_id=c.trace_id, agent_id=self.request.agent_id, detail=detail,
            failure_mode=mode))

    def _exceed(self, what: str, **detail: Any) -> BudgetExceeded:
        self._emit(EventType.BUDGET_EXCEEDED, budget=what, **detail)
        return BudgetExceeded(f"{what} budget exceeded")

    def _check_time(self) -> None:
        for s in self._chain():
            if s._clock() - s._started > s._limits.timeout_seconds:
                raise self._exceed("timeout")

    def step(self, cost: float = 0.0) -> None:
        cost = _valid_cost(cost)
        self._check_time()
        for s in self._chain():
            if s._steps + 1 > s._limits.max_steps:
                raise self._exceed("steps", limit=s._limits.max_steps)
            if s._cost + cost > s._limits.cost_budget:
                raise self._exceed("cost", limit=s._limits.cost_budget)
            for a in s._accounts:
                if a.steps + 1 > a.max_steps:
                    raise self._exceed("steps", limit=a.max_steps, ledger=a.label)
                if a.cost + cost > a.cost_budget:
                    raise self._exceed("cost", limit=a.cost_budget, ledger=a.label)
        for s in self._chain():
            s._steps += 1
            s._cost += cost
            for a in s._accounts:
                a.steps += 1
                a.cost += cost
        self._emit(EventType.STEP, steps=self.steps, cost=self.cost)

    def use_tool(self, tool: str, cost: float = 0.0) -> None:
        _valid_cost(cost)
        if tool not in self.allowed:
            self._emit(EventType.TOOL_DENIED, tool=tool)
            raise ToolNotAllowed(f"tool not allowed: {tool}")
        self.step(cost)
        self._emit(EventType.TOOL_ALLOWED, tool=tool)

    def check_proposed_actions(self, actions: list[Any]) -> None:
        """Autonomy cap: no proposed action may need more autonomy than the manifest holds."""
        cap = self.manifest.autonomy_level
        for a in actions:
            need = AutonomyLevel(a.get("required_autonomy", "L0") if isinstance(a, dict)
                                 else a.required_autonomy)
            if need.rank > cap.rank:
                self._emit(EventType.AUTONOMY_EXCEEDED, required=need.value, cap=cap.value)
                raise AutonomyExceeded(
                    f"action needs autonomy {need.value}, agent capped at {cap.value}")

    def spawn_child(self, agent_id: str, task_id: str) -> AgentRequest:
        """Build a child request one level deeper; bounded by max_depth. The child inherits
        (never widens) tools and the *remaining* budget; its spend is debited from this session
        and all ancestors. The request is registered with the guard: only requests minted here
        are accepted as children by ``ExecutionGuard.authorize`` (single use)."""
        if self.depth + 1 > self.limits.max_depth:
            self._emit(EventType.BUDGET_EXCEEDED, budget="depth", limit=self.limits.max_depth)
            raise DepthExceeded("max recursion depth exceeded")
        self.step()
        steps_left = self.limits.max_steps - self.steps
        time_left = self.limits.timeout_seconds - (self._clock() - self._started)
        if steps_left < 1:
            raise self._exceed("steps", limit=self.limits.max_steps)
        if time_left <= 0:
            raise self._exceed("timeout")
        remaining = self.limits.model_copy(update={
            "max_steps": steps_left,
            "cost_budget": max(0.0, self.limits.cost_budget - self.cost),
            "timeout_seconds": time_left})
        ctx = self.request.context.model_copy(update={
            "task_id": task_id, "parent_task_id": self.request.context.task_id,
            "depth": self.depth + 1, "limits": remaining,
            "allowed_tools": sorted(self.allowed)})
        child = AgentRequest(agent_id=agent_id, requested_by=f"agent:{self.request.agent_id}",
                             input={}, context=ctx)
        if self._guard is not None:
            kids = self._guard._children
            while len(kids) >= self._guard._max_child_tokens:          # bound the token map: evict the oldest unused
                kids.pop(next(iter(kids)))
            kids[child.request_id] = (self, child.model_dump_json())
        self._emit(EventType.CHILD_SPAWNED, child_agent=agent_id, depth=self.depth + 1)
        return child

    def usage(self) -> ResultUsage:
        return ResultUsage(steps=self.steps, cost=self.cost,
                           duration_seconds=self._clock() - self._started)


class ExecutionGuard:
    def __init__(self, registry: ManifestRegistry, sink: EventSink | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 requester_policy: Callable[[AgentRequest], bool] | None = None,
                 require_requester_policy: bool = False, per_task_ledger: bool = True,
                 tenant_budgets: "dict[str, ExecutionLimits] | None" = None) -> None:
        """Root-spend ledgers (A7). ``per_task_ledger`` (default on): all root sessions with the
        same (tenant_id, task_id) share one steps/cost account capped by the first request's
        limits, so re-minting root requests cannot reset the budget. ``tenant_budgets``
        (optional, per tenant ``ExecutionLimits``: only ``max_steps``/``cost_budget`` are used)
        adds a tenant-wide cap across ALL tasks; when given, root requests for tenants not listed
        are refused. The embedding application must still choose sensible task ids / tenant caps:
        a caller that varies ``task_id`` per request evades the per-task ledger, only
        ``tenant_budgets`` bounds that. Ledgers live in process memory."""
        self._per_task_ledger = per_task_ledger
        self._max_child_tokens = 10_000
        self._tenant_budgets = dict(tenant_budgets) if tenant_budgets is not None else None
        self._ledger: dict[tuple, _Account] = {}
        self.registry, self.sink, self._clock = registry, sink or ListEventSink(), clock
        # Optional allow policy for root requests' ``requested_by`` (an unauthenticated claim
        # until the backend identity layer vouches for it).
        self.requester_policy = requester_policy
        self.require_requester_policy = require_requester_policy
        self._children: dict[str, tuple[GuardSession, str]] = {}

    def _refuse_event(self, req: AgentRequest, reason: str) -> None:
        c = req.context
        self.sink.emit(AgentExecutionEvent(
            type=EventType.REFUSED, tenant_id=c.tenant_id, project_id=c.project_id,
            task_id=c.task_id, trace_id=c.trace_id, agent_id=req.agent_id,
            detail={"reason": reason}))

    def _parent_for(self, req: AgentRequest) -> "GuardSession | None":
        ctx = req.context
        if ctx.depth == 0 and ctx.parent_task_id is None:
            if self.requester_policy is None:
                if self.require_requester_policy:
                    raise ContextViolation("no requester_policy configured; root requests refused")
                return None
            try:
                permitted = bool(self.requester_policy(req))
            except Exception:                 # a crashing policy fails closed
                permitted = False
            if not permitted:
                raise ContextViolation("requester not permitted")
            return None
        token = self._children.pop(req.request_id, None)
        if token is None or token[1] != req.model_dump_json():
            raise ContextViolation("child request was not issued by a parent session")
        return token[0]

    def _accounts_for(self, req: AgentRequest, parent: "GuardSession | None") -> list[_Account]:
        if parent is not None:
            return []
        c, out = req.context, []
        if self._tenant_budgets is not None:
            cap = self._tenant_budgets.get(c.tenant_id)
            if cap is None:
                raise ContextViolation("tenant has no configured budget")
            out.append(self._ledger.setdefault(
                ("tenant", c.tenant_id),
                _Account(cap.max_steps, cap.cost_budget, f"tenant:{c.tenant_id}")))
        if self._per_task_ledger:
            out.append(self._ledger.setdefault(
                ("task", c.tenant_id, c.task_id),
                _Account(c.limits.max_steps, c.limits.cost_budget, f"task:{c.task_id}")))
        return out

    def authorize(self, req: AgentRequest) -> GuardSession:
        req = req.model_copy(deep=True)       # snapshot: later caller mutation cannot widen it
        try:
            # Re-validate: model_construct / model_copy(update=...) skip validation (I2A-4),
            # so NaN/inf/negative limits or wrong types must not reach the budget arithmetic.
            req = AgentRequest.model_validate(req.model_dump())
        except Exception as exc:
            try:
                self._refuse_event(req, "ContextViolation: request failed validation")
            except Exception:
                pass
            raise ContextViolation("request failed validation") from exc
        ctx: AgentExecutionContext = req.context
        try:
            parent = self._parent_for(req)
            accounts = self._accounts_for(req, parent)
            manifest = self.registry.get_executable(req.agent_id, ctx.agent_version)
            extra_tools = set(ctx.allowed_tools) - set(manifest.tool_permissions)
            if extra_tools:
                raise ContextViolation(
                    f"context grants tools outside manifest: {sorted(extra_tools)}")
            lim, cap = ctx.limits, manifest.resource_limits
            if not (lim.max_steps <= cap.max_steps and lim.max_depth <= cap.max_depth
                    and lim.timeout_seconds <= cap.timeout_seconds
                    and lim.cost_budget <= cap.cost_budget):     # NaN-safe: fails closed
                raise ContextViolation("context limits exceed manifest resource_limits")
            if ctx.depth > lim.max_depth:
                raise DepthExceeded("max recursion depth exceeded")
            # the manifest's own timeout also applies
            lim = lim.model_copy(update={
                "timeout_seconds": min(lim.timeout_seconds, manifest.timeout_seconds)})
        except (RegistryError, LookupError, GuardViolation) as exc:
            self._refuse_event(req, f"{type(exc).__name__}: {exc}")
            raise
        session = GuardSession(req, manifest, lim, frozenset(ctx.allowed_tools),
                               self.sink, self._clock, guard=self, parent=parent)
        session._accounts = accounts
        session._emit(EventType.STARTED, agent_version=ctx.agent_version,
                      model_version=ctx.model_version, policy_version=ctx.policy_version,
                      sandbox_id=ctx.sandbox_id)
        return session

    def run(self, req: AgentRequest, runtime: AgentRuntime) -> AgentResult:
        """Authorize, run, and always return a contract AgentResult (never raises: guard
        violations and unexpected runtime errors both become FAILED/REFUSED results)."""
        try:
            session = self.authorize(req)
        except (RegistryError, LookupError, GuardViolation) as exc:
            return AgentResult(request_id=req.request_id, agent_id=req.agent_id,
                               status=ResultStatus.REFUSED,
                               error=AgentError(code=getattr(exc, "code", "refused"),
                                                message=str(exc),
                                                failure_mode=FailureMode.POLICY_VIOLATION))
        try:
            output = runtime.execute(req, session)
            session._check_time()          # a run that overran its deadline is not a success
            session._emit(EventType.COMPLETED)
            return AgentResult(request_id=req.request_id, agent_id=req.agent_id,
                               status=ResultStatus.SUCCEEDED, output=output,
                               usage=session.usage())
        except GuardViolation as exc:
            session._emit(EventType.FAILED, code=exc.code, failure_mode=exc.failure_mode)
            return AgentResult(request_id=req.request_id, agent_id=req.agent_id,
                               status=ResultStatus.FAILED, usage=session.usage(),
                               error=AgentError(code=exc.code, message=str(exc),
                                                failure_mode=exc.failure_mode))
        except Exception as exc:           # never leak internals; always a terminal event
            session._emit(EventType.FAILED, code="runtime_error", error=type(exc).__name__,
                          failure_mode=FailureMode.RUNTIME_ERROR)
            return AgentResult(request_id=req.request_id, agent_id=req.agent_id,
                               status=ResultStatus.FAILED, usage=session.usage(),
                               error=AgentError(code="runtime_error",
                                                message="agent runtime failed",
                                                failure_mode=FailureMode.RUNTIME_ERROR))

    def approve_result(self, result: AgentResult, approver: str) -> AgentResult:
        """approve_result that also rejects any registered agent id as approver."""
        return approve_result(result, approver, [i for i, _ in self.registry.list_manifests()])


def approve_result(result: AgentResult, approver: str,
                   known_agent_ids: Iterable[str] = ()) -> AgentResult:
    """Record approval of an agent's output. Agents (the producer, any known agent id, or any
    ``agent``-kind principal in any spelling) can never approve output."""
    if is_agent_principal(approver, [result.agent_id, *known_agent_ids]):
        raise SelfApprovalError("agents cannot approve agent output")
    return AgentResult.model_validate({**result.model_dump(), "approved_by": approver})
