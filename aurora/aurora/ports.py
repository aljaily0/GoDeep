"""Persistence ports (increment 3).

Protocols that let the registries / tool gateway / execution guard be backed by the backend's
PostgreSQL later, without ``aurora`` importing ``backend`` (ADR-0008). The in-memory
implementations here are the defaults and reproduce the previous behaviour exactly.

Contract for implementers (important for a database-backed store):
  * Stores hold *state only*; all policy (separation of duties, lifecycle, digests, expiry,
    fail-closed rules) stays in the registry / gateway, which call the store after every change.
  * A read of something absent returns ``None`` / ``False`` (never raises); the caller decides.
  * Stores must be tenant-agnostic here: tenant scoping of kill switches / allow-lists is by the
    tenant id key the gateway passes. Stores must not widen or cache across tenants.
  * ``ManifestStore.get`` may return the live mutable record (in-memory) or a fresh copy (DB);
    the registry always calls ``put`` after mutating, so both work.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, runtime_checkable

from .agent_contract import AgentExecutionEvent, AgentManifest, AgentState, AutonomyLevel
from .contracts import utc_now


# --- records ---------------------------------------------------------------
@dataclass(frozen=True)
class AutonomyGrant:
    agent_id: str
    version: str
    level: AutonomyLevel
    granted_by: str
    granted_at: datetime = field(default_factory=utc_now)
    expires_at: datetime | None = None      # None = no expiry
    revoked_at: datetime | None = None
    revoked_by: str | None = None
    revoke_reason: str = ""

    def is_active(self, now: datetime) -> bool:
        """Fail closed: revoked, expired, or an un-comparable clock all mean "not active"."""
        if self.revoked_at is not None:
            return False
        if self.expires_at is None:
            return True
        try:
            return now < self.expires_at
        except TypeError:   # naive vs aware: treat as expired
            return False


@dataclass
class ManifestRecord:
    manifest: AgentManifest
    state: AgentState
    registered_by: str
    approved_digest: str | None = None
    history: list[tuple[AgentState, str]] = field(default_factory=list)


# --- ports -----------------------------------------------------------------
@runtime_checkable
class ManifestStore(Protocol):
    def get(self, agent_id: str, version: str) -> ManifestRecord | None: ...
    def put(self, agent_id: str, version: str, record: ManifestRecord) -> None: ...
    def keys(self) -> tuple[tuple[str, str], ...]: ...


@runtime_checkable
class GrantStore(Protocol):
    def get(self, agent_id: str, version: str) -> AutonomyGrant | None: ...
    def put(self, grant: AutonomyGrant) -> None: ...


@runtime_checkable
class KillSwitchStore(Protocol):
    def is_global(self) -> bool: ...
    def set_global(self, on: bool) -> None: ...
    def is_tenant(self, tenant_id: str) -> bool: ...
    def set_tenant(self, tenant_id: str, on: bool) -> None: ...


@runtime_checkable
class ToolPinStore(Protocol):
    def get(self, tool_name: str) -> str | None: ...
    def put(self, tool_name: str, definition_hash: str) -> None: ...


@runtime_checkable
class TenantAllowlistStore(Protocol):
    """Per-tenant tool allow-list. ``get`` returns None when the tenant has none (= deny all)."""
    def get(self, tenant_id: str) -> frozenset[str] | None: ...
    def put(self, tenant_id: str, tools: frozenset[str]) -> None: ...


@runtime_checkable
class DecisionLedger(Protocol):
    """Single-use trust decisions: ``consume`` atomically records a decision id and returns
    True the first time, False if it was already consumed (a DB adapter needs a unique
    constraint / INSERT ... ON CONFLICT DO NOTHING)."""
    def consume(self, decision_id: str) -> bool: ...


@runtime_checkable
class EventSink(Protocol):
    def emit(self, event: AgentExecutionEvent) -> None: ...


# --- in-memory defaults ----------------------------------------------------
class InMemoryManifestStore:
    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], ManifestRecord] = {}

    def get(self, agent_id: str, version: str) -> ManifestRecord | None:
        return self.entries.get((agent_id, version))

    def put(self, agent_id: str, version: str, record: ManifestRecord) -> None:
        self.entries[(agent_id, version)] = record

    def keys(self) -> tuple[tuple[str, str], ...]:
        return tuple(self.entries)


class InMemoryGrantStore:
    def __init__(self) -> None:
        self._grants: dict[tuple[str, str], AutonomyGrant] = {}

    def get(self, agent_id: str, version: str) -> AutonomyGrant | None:
        return self._grants.get((agent_id, version))

    def put(self, grant: AutonomyGrant) -> None:
        self._grants[(grant.agent_id, grant.version)] = grant


class InMemoryKillSwitchStore:
    def __init__(self) -> None:
        self._global = False
        self._tenants: set[str] = set()

    def is_global(self) -> bool:
        return self._global

    def set_global(self, on: bool) -> None:
        self._global = bool(on)

    def is_tenant(self, tenant_id: str) -> bool:
        return tenant_id in self._tenants

    def set_tenant(self, tenant_id: str, on: bool) -> None:
        (self._tenants.add if on else self._tenants.discard)(tenant_id)


class InMemoryToolPinStore:
    def __init__(self) -> None:
        self._pins: dict[str, str] = {}

    def get(self, tool_name: str) -> str | None:
        return self._pins.get(tool_name)

    def put(self, tool_name: str, definition_hash: str) -> None:
        self._pins[tool_name] = definition_hash


class InMemoryTenantAllowlistStore:
    def __init__(self) -> None:
        self._allow: dict[str, frozenset[str]] = {}

    def get(self, tenant_id: str) -> frozenset[str] | None:
        return self._allow.get(tenant_id)

    def put(self, tenant_id: str, tools: frozenset[str]) -> None:
        self._allow[tenant_id] = frozenset(tools)


class InMemoryDecisionLedger:
    def __init__(self) -> None:
        self._used: set[str] = set()

    def consume(self, decision_id: str) -> bool:
        if decision_id in self._used:
            return False
        self._used.add(decision_id)
        return True


class ListEventSink:
    """Default in-memory EventSink (also re-exported from ``execution_guard``)."""
    def __init__(self) -> None:
        self.events: list[AgentExecutionEvent] = []

    def emit(self, event: AgentExecutionEvent) -> None:
        self.events.append(event)
