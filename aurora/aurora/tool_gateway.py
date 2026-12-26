"""ToolGateway: the single choke point for tool calls.

Order per call: emit tool.called -> kill switches -> registered -> tenant allow-list ->
definition hash pin -> taint/provenance policy -> manifest/context allow-list + budgets
(GuardSession.use_tool) -> execute. Every outcome is an AgentExecutionEvent. Fail closed:
unknown tenant allow-list, unknown tool, changed definition, active kill switch => blocked.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from .agent_contract import AgentExecutionEvent, EventType
from .execution_guard import GuardSession, GuardViolation
from .principals import is_agent_principal
from .ports import (
    EventSink, InMemoryKillSwitchStore, InMemoryTenantAllowlistStore, InMemoryToolPinStore,
    KillSwitchStore, ListEventSink, TenantAllowlistStore, ToolPinStore,
)
from .taint import Provenance, TaintPolicy, Tainted, _strip as unwrap


class ToolBlocked(GuardViolation):
    code = "tool_blocked"


class KillSwitchActive(ToolBlocked):
    code = "kill_switch"


class ToolDefinitionChanged(ToolBlocked):
    code = "tool_definition_changed"


class InjectionBlocked(ToolBlocked):
    code = "injection_blocked"


class ToolExecutionError(GuardViolation):
    code = "tool_failed"


class ToolDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(min_length=1, max_length=100)
    version: str = "1"
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=dict)
    security_relevant_args: tuple[str, ...] = ()   # e.g. recipient, target, url, command
    path_args: tuple[str, ...] = ()                # must stay in sandbox if value is untrusted
    cost: float = Field(default=0.0, ge=0, allow_inf_nan=False)   # charged per call (I2A-10)
    action_class: str | None = None                # e.g. SOC observe/triage/contain (soc_policy)
    capabilities: tuple[str, ...] = ()             # declared capabilities (offensive-tool lint)

    def definition_hash(self) -> str:
        d = self.model_dump(mode="json")
        if d.get("cost") == 0:
            d.pop("cost")            # keeps pre-cost definition hashes stable
        if d.get("action_class") is None:
            d.pop("action_class")
        if not d.get("capabilities"):
            d.pop("capabilities")
        blob = json.dumps(d, sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(blob.encode()).hexdigest()


class Tool(Protocol):
    def definition(self) -> ToolDefinition: ...
    def call(self, **kwargs: Any) -> Any: ...


class ToolPolicy(Protocol):
    """Optional extra policy (e.g. SOC authorization): checked at registration and per call.
    ``check_call`` raises ``ToolBlocked`` to deny (its ``audit`` attribute, a dict, is added to the
    deny event) and returns a dict of audit details that is attached to the result event."""
    def check_registration(self, definition: ToolDefinition) -> None: ...
    def check_call(self, session: GuardSession, definition: ToolDefinition,
                   args: dict[str, Any]) -> dict[str, Any]: ...


def _bad_principal(p: object, agent_ids=()) -> bool:
    """True unless ``p`` is a non-agent principal (shared normalising check, I2A-1; accepts the
    typed ``Principal``). Non-str/Principal, empty, any-spelling ``agent:`` and known agent ids
    are all refused."""
    if isinstance(p, str) and not p.strip():
        return True
    return is_agent_principal(p, agent_ids)


class ToolCaller:
    """Call-only facade for agent/runtime code: no admin methods (kill switch, allow-lists,
    registration), no policy, no stores. ``selected_by`` and ``sandbox_root`` are bound by the
    operator when the facade is created (``gateway.caller(...)``) and are NOT parameters of
    ``call`` - the holder cannot widen its own sandbox or claim a trusted tool selection.
    ``call`` is a closure (no bound method / ``__self__``); closure cells still reference the
    gateway for deliberately hostile in-process code (hygiene only; the real boundary is a
    process)."""
    __slots__ = ("call",)

    def __init__(self, gateway: "ToolGateway", selected_by: Provenance | None,
                 sandbox_root: str | None) -> None:
        gw_call = gateway.call

        def call(session: GuardSession, tool_name: str,
                 args: dict[str, Any] | None = None) -> Tainted:
            return gw_call(session, tool_name, args, selected_by=selected_by,
                           sandbox_root=sandbox_root)
        object.__setattr__(self, "call", call)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("ToolCaller is read-only")


class ToolGateway:
    def __init__(self, sink: EventSink | None = None, policy: TaintPolicy | None = None, *,
                 pins: ToolPinStore | None = None, allowlists: TenantAllowlistStore | None = None,
                 kill_switches: KillSwitchStore | None = None,
                 known_agent_ids: "frozenset[str] | set[str]" = frozenset(),
                 tool_policy: "ToolPolicy | None" = None) -> None:
        """State ports default to in-memory; pass DB-backed ones to persist pins, tenant
        allow-lists and kill switches. Tool objects themselves are always process-local."""
        self._agent_ids = frozenset(known_agent_ids)   # ids refused as admin principals
        self._tool_policy = tool_policy
        self.sink = sink or ListEventSink()
        self.policy = policy or TaintPolicy()
        self._tools: dict[str, Tool] = {}
        self._pins: ToolPinStore = pins if pins is not None else InMemoryToolPinStore()
        self._allow: TenantAllowlistStore = (
            allowlists if allowlists is not None else InMemoryTenantAllowlistStore())
        self._kill: KillSwitchStore = (
            kill_switches if kill_switches is not None else InMemoryKillSwitchStore())

    # --- administration (humans / system only; agents refused) ----------
    def register_tool(self, tool: Tool, registered_by: str, pinned_hash: str | None = None) -> str:
        if _bad_principal(registered_by, self._agent_ids):
            raise PermissionError("agents cannot register tools")
        d = tool.definition()
        if self._tool_policy is not None:
            self._tool_policy.check_registration(d)    # raises (e.g. offensive tool) -> not registered
        if d.name in self._tools:
            raise ValueError(f"tool already registered: {d.name}")
        h = d.definition_hash()
        if pinned_hash is not None and pinned_hash != h:
            raise ToolDefinitionChanged(f"definition hash differs from pin for {d.name}")
        stored = self._pins.get(d.name)   # a persisted pin survives restarts
        if stored is not None and stored != h:
            raise ToolDefinitionChanged(f"definition hash differs from stored pin for {d.name}")
        self._tools[d.name] = tool
        self._pins.put(d.name, h)
        return h

    def set_tenant_allowlist(self, tenant_id: str, tools: set[str] | frozenset[str],
                             actor: str) -> None:
        if _bad_principal(actor, self._agent_ids):
            raise PermissionError("agents cannot change tenant allow-lists")
        self._allow.put(tenant_id, frozenset(tools))

    def _admin_event(self, actor: str, tenant: str | None, state: str, reason: str) -> None:
        self.sink.emit(AgentExecutionEvent(
            type=EventType.KILL_SWITCH, tenant_id=tenant or "*", project_id="*", task_id="-",
            trace_id="-", agent_id=str(actor), detail={"state": state, "reason": reason}))

    def kill_global(self, actor: str, reason: str) -> None:
        if _bad_principal(actor, self._agent_ids):
            raise PermissionError("agents cannot operate the kill switch")
        self._kill.set_global(True)
        self._admin_event(actor, None, "global_on", reason)

    def resume_global(self, actor: str, reason: str) -> None:
        if _bad_principal(actor, self._agent_ids):
            raise PermissionError("agents cannot operate the kill switch")
        self._kill.set_global(False)
        self._admin_event(actor, None, "global_off", reason)

    def kill_tenant(self, tenant_id: str, actor: str, reason: str) -> None:
        if _bad_principal(actor, self._agent_ids):
            raise PermissionError("agents cannot operate the kill switch")
        self._kill.set_tenant(tenant_id, True)
        self._admin_event(actor, tenant_id, "tenant_on", reason)

    def resume_tenant(self, tenant_id: str, actor: str, reason: str) -> None:
        if _bad_principal(actor, self._agent_ids):
            raise PermissionError("agents cannot operate the kill switch")
        self._kill.set_tenant(tenant_id, False)
        self._admin_event(actor, tenant_id, "tenant_off", reason)

    def caller(self, *, selected_by: Provenance | None = None,
               sandbox_root: str | None = None) -> ToolCaller:
        """Narrow call-only handle for agent code (no admin API). The operator binds the
        tool-selection provenance (default None = unlabelled = untrusted) and the sandbox
        root here; the holder cannot change them per call (I3A-1)."""
        return ToolCaller(self, selected_by, sandbox_root)

    # --- the call path ---------------------------------------------------
    def call(self, session: GuardSession, tool_name: str, args: dict[str, Any] | None = None, *,
             selected_by: Provenance | None = None, sandbox_root: str | None = None) -> Tainted:
        """Run a tool. ``args`` values may be ``Tainted`` (or nested containers of them);
        ``selected_by`` labels whatever decided to call this tool (None => unlabelled =>
        treated as untrusted). Returns the result labelled TOOL_OUTPUT (untrusted)."""
        tenant = session.request.context.tenant_id
        # Kill switch first, before touching ``args`` at all (no __str__/serialisation of
        # caller-supplied objects while killed, and the denial is always audited; I3A-5).
        try:
            arg_keys = sorted(str(k) for k in dict(args or {}))
        except Exception:
            arg_keys = []

        def deny(exc: ToolBlocked, **detail: Any) -> ToolBlocked:
            session._emit(EventType.TOOL_DENIED, tool=tool_name, reason=exc.code, **detail)
            return exc

        kill_global = self._kill.is_global()
        if kill_global or self._kill.is_tenant(tenant):
            session._emit(EventType.TOOL_CALLED, tool=tool_name, arg_keys=arg_keys)
            raise deny(KillSwitchActive("kill switch active"),
                       scope="global" if kill_global else "tenant")
        try:
            args = dict(args or {})
            plain_args = unwrap(args)
            # never call user __str__: unknown objects are rendered by type name only
            digest = hashlib.sha256(json.dumps(
                plain_args, sort_keys=True,
                default=lambda o: f"<{type(o).__name__}>").encode()).hexdigest()
        except Exception:
            session._emit(EventType.TOOL_CALLED, tool=tool_name, arg_keys=arg_keys)
            raise deny(ToolBlocked("arguments are not serialisable")) from None
        session._emit(EventType.TOOL_CALLED, tool=tool_name, arg_keys=arg_keys,
                      args_sha256=digest)
        tool = self._tools.get(tool_name)
        if tool is None:
            raise deny(ToolBlocked(f"unknown tool: {tool_name}"))
        if tool_name not in (self._allow.get(tenant) or frozenset()):
            raise deny(ToolBlocked(f"tool not allowed for tenant: {tool_name}"))
        definition = tool.definition()
        pinned = self._pins.get(tool_name)
        if (definition.name != tool_name or pinned is None
                or definition.definition_hash() != pinned):
            raise deny(ToolDefinitionChanged(f"tool definition changed: {tool_name}"),
                       pinned=pinned, seen=definition.definition_hash())
        violations = self.policy.check(tool_name, definition.security_relevant_args,
                                       definition.path_args, selected_by, args, sandbox_root)
        if violations:
            session._emit(EventType.INJECTION_BLOCKED, tool=tool_name, violations=violations)
            raise InjectionBlocked("; ".join(violations))
        audit: dict[str, Any] = {}
        if self._tool_policy is not None:
            try:
                audit = dict(self._tool_policy.check_call(session, definition, plain_args) or {})
            except ToolBlocked as exc:
                raise deny(exc, **dict(getattr(exc, "audit", {}) or {})) from exc
            except Exception:                          # a crashing policy fails closed
                raise deny(ToolBlocked("tool policy error")) from None
        session.use_tool(tool_name, definition.cost)   # manifest/context allow-list, step/cost/timeout budgets
        try:
            result = tool.call(**plain_args)
        except Exception as exc:
            session._emit(EventType.TOOL_FAILED, tool=tool_name, error=type(exc).__name__, **audit)
            raise ToolExecutionError(f"{tool_name} failed: {type(exc).__name__}") from exc
        session._emit(EventType.TOOL_RESULT, tool=tool_name, **audit)
        return Tainted(result, Provenance.TOOL_OUTPUT, tool_name)


TOOL_MODELS: tuple[type[BaseModel], ...] = (ToolDefinition,)
