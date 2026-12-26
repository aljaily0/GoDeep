"""Gateway ports (protocols) with in-memory defaults. Production adapters (PG ledger, chained audit, Vault) live in
the hosting service; the gateway depends only on these shapes. None of the records below may carry prompt or
response content."""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping, Protocol, runtime_checkable

from aurora.retrieval import Classification

BUDGET_KEYS = ("tenant_monthly_tokens", "tenant_monthly_cost", "task_tokens", "task_cost")


@dataclass(frozen=True)
class TenantAIPolicy:
    """Per-tenant AI policy. Absence of a policy means: no external dispatch (local models only)."""
    external_enabled: bool = False
    max_external_classification: Classification = Classification.PUBLIC   # RESTRICTED is never external
    allowed_providers: tuple[str, ...] = ()
    allowed_purposes: tuple[str, ...] = ()
    redact_pii_external: bool = True
    block_on_injection: bool = True
    budgets: Mapping[str, float | int | None] = field(default_factory=dict)

    def limit(self, key: str) -> float | None:
        v = self.budgets.get(key)
        return None if v is None else float(v)


@runtime_checkable
class PolicyStore(Protocol):
    def get(self, tenant_id: str) -> TenantAIPolicy | None: ...


class InMemoryPolicyStore:
    def __init__(self, policies: Mapping[str, TenantAIPolicy] | None = None) -> None:
        self._p = dict(policies or {})

    def get(self, tenant_id: str) -> TenantAIPolicy | None:
        return self._p.get(tenant_id)

    def set(self, tenant_id: str, policy: TenantAIPolicy) -> None:
        self._p[tenant_id] = policy


@runtime_checkable
class TaskResolver(Protocol):
    def resolve(self, tenant_id: str, task_id: int) -> str | None:
        """Canonical task key when the task exists AND belongs to the tenant, else None."""


class InMemoryTaskResolver:
    def __init__(self, tasks: Mapping[str, set[int]] | None = None) -> None:
        self._t = {k: set(v) for k, v in (tasks or {}).items()}

    def resolve(self, tenant_id: str, task_id: int) -> str | None:
        return f"{tenant_id}/task/{task_id}" if task_id in self._t.get(tenant_id, ()) else None


@runtime_checkable
class ManifestLookup(Protocol):
    def __call__(self, agent_id: str, version: str) -> Any | None:
        """ACTIVE AgentManifest for ``agent_id``@``version`` or None (unknown / not active)."""


def manifest_registry_lookup(manifests: Any) -> ManifestLookup:
    """Adapt ``aurora.platform_registry.ManifestRegistry.get_executable`` (raises when not ACTIVE)."""
    def _lookup(agent_id: str, version: str) -> Any | None:
        try:
            return manifests.get_executable(agent_id, version)
        except Exception:
            return None
    return _lookup


class BudgetDenied(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code        # "budget_exceeded" | "cost_unverifiable"


@dataclass(frozen=True)
class Reservation:
    id: str
    tenant_id: str
    task_key: str | None
    period: str
    tokens: int
    cost: float | None


@runtime_checkable
class BudgetLedger(Protocol):
    def reserve(self, *, tenant_id: str, task_key: str | None, period: str, tokens: int, cost: float | None,
                limits: Mapping[str, float | None]) -> Reservation:
        """Atomically check limits against settled+reserved usage and reserve. Raises BudgetDenied."""
    def settle(self, reservation: Reservation, *, tokens: int, cost: float | None) -> None: ...
    def release(self, reservation: Reservation) -> None: ...


class InMemoryBudgetLedger:
    """Thread-safe: reserve is check-and-add under one lock, so concurrent requests cannot overspend."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._used: dict[tuple, list[float]] = {}       # scope -> [tokens, cost] (settled + reserved)
        self._open: dict[str, Reservation] = {}

    def usage(self, scope: tuple) -> tuple[float, float]:
        with self._lock:
            u = self._used.get(scope, [0.0, 0.0])
            return u[0], u[1]

    def reserve(self, *, tenant_id, task_key, period, tokens, cost, limits):
        if tokens < 0 or (cost is not None and cost < 0):
            raise BudgetDenied("budget_exceeded")
        t_tok, t_cost = limits.get("tenant_monthly_tokens"), limits.get("tenant_monthly_cost")
        k_tok, k_cost = limits.get("task_tokens"), limits.get("task_cost")
        cost_limited = any(x is not None for x in (t_cost, k_cost if task_key else None))
        if cost_limited and cost is None:
            raise BudgetDenied("cost_unverifiable")
        c = cost or 0.0
        tscope, kscope = ("tenant", tenant_id, period), ("task", tenant_id, task_key)
        with self._lock:
            tu = self._used.setdefault(tscope, [0.0, 0.0])
            ku = self._used.setdefault(kscope, [0.0, 0.0]) if task_key else None
            if t_tok is not None and tu[0] + tokens > t_tok:
                raise BudgetDenied("budget_exceeded")
            if t_cost is not None and tu[1] + c > t_cost + 1e-12:
                raise BudgetDenied("budget_exceeded")
            if ku is not None:
                if k_tok is not None and ku[0] + tokens > k_tok:
                    raise BudgetDenied("budget_exceeded")
                if k_cost is not None and ku[1] + c > k_cost + 1e-12:
                    raise BudgetDenied("budget_exceeded")
            tu[0] += tokens
            tu[1] += c
            if ku is not None:
                ku[0] += tokens
                ku[1] += c
            r = Reservation(str(uuid.uuid4()), tenant_id, task_key, period, tokens, cost)
            self._open[r.id] = r
            return r

    def _pop(self, r: Reservation) -> bool:
        return self._open.pop(r.id, None) is not None

    def settle(self, reservation, *, tokens, cost):
        with self._lock:
            if not self._pop(reservation):
                return                                    # idempotent
            self._adjust(reservation, tokens - reservation.tokens,
                         (cost if cost is not None else (reservation.cost or 0.0)) - (reservation.cost or 0.0))

    def release(self, reservation):
        with self._lock:
            if not self._pop(reservation):
                return
            self._adjust(reservation, -reservation.tokens, -(reservation.cost or 0.0))

    def _adjust(self, r: Reservation, dtok: float, dcost: float) -> None:
        scopes = [("tenant", r.tenant_id, r.period)] + ([("task", r.tenant_id, r.task_key)] if r.task_key else [])
        for s in scopes:
            u = self._used.setdefault(s, [0.0, 0.0])
            u[0] = max(0.0, u[0] + dtok)
            u[1] = max(0.0, u[1] + dcost)


@dataclass(frozen=True)
class UsageRecord:
    """Metering record. Metadata only."""
    request_id: str
    tenant_id: str
    task_id: int | None
    execution_id: str | None
    agent_id: str | None
    principal: str
    purpose: str
    outcome: str                          # allowed | denied | failed
    code: str                             # "ok" or the denial/failure code
    provider: str | None
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    usage_source: str                     # provider | estimate | none
    cost_estimated: float | None
    cost_reported: float | None
    currency: str | None
    latency_ms: float | None
    attempts: int
    trace_id: str
    at: datetime
    cached_input_tokens: int | None = None
    total_tokens: int | None = None
    classification_declared: str | None = None
    classification_effective: str | None = None
    location: str | None = None


@dataclass(frozen=True)
class AuditDecision:
    """Decision record for the audit chain. Metadata only: no prompt, message or response text."""
    request_id: str
    tenant_id: str
    principal: str
    purpose: str
    outcome: str
    code: str
    reason: str
    declared_classification: str
    effective_classification: str
    provider: str | None
    model: str | None
    location: str | None
    prompt: Mapping[str, Any]
    redactions: Mapping[str, int]
    injection_flagged: bool
    routing_reasons: tuple[str, ...]
    task_id: int | None
    execution_id: str | None
    agent_id: str | None
    trace_id: str
    at: datetime
    # External Data Egress Firewall evidence (None when the request was never external-eligible). Never contains the
    # original private text: only the normalised public query (when allowed), its sha256, decision and category names.
    egress: Mapping[str, Any] | None = None


@runtime_checkable
class UsageSink(Protocol):
    def record(self, record: UsageRecord) -> None: ...


@runtime_checkable
class AuditSink(Protocol):
    def record(self, decision: AuditDecision) -> None: ...


class InMemoryUsageSink:
    def __init__(self) -> None:
        self.records: list[UsageRecord] = []
        self._lock = threading.Lock()

    def record(self, record: UsageRecord) -> None:
        with self._lock:
            self.records.append(record)


class InMemoryAuditSink:
    def __init__(self) -> None:
        self.records: list[AuditDecision] = []
        self._lock = threading.Lock()

    def record(self, decision: AuditDecision) -> None:
        with self._lock:
            self.records.append(decision)
