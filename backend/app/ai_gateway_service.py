"""Backend wiring of the AURORA AI Gateway (Phase 2; see docs/01-architecture/ai-architecture/AI_GATEWAY_INTEGRATION.md).

`aurora.ai_gateway.AIGateway` is the ONLY path to a model. This module supplies its production ports on top of the
existing backend infrastructure (nothing is re-implemented):

  * PgPolicyStore       ai_tenant_policies (tenant-scoped transaction, never cached: a change is seen by every worker)
  * PgBudgetLedger      ai_budget_counters; reserve/settle/release each run in their OWN short transaction under
                        SELECT ... FOR UPDATE and commit immediately, so concurrent requests see reservations
  * PgEvidenceSink      ai_usage_records + the chained audit (append_audit_event) in ONE short transaction of its own
                        (evidence persists even if the caller's transaction later rolls back); metadata only
  * DbTaskResolver      a task must exist in that organization; budget key f"task:{id}"
  * kill switch         PgKillSwitchStore (kernel_kill_switches) when the kernel is persistent, else the kernel's
                        in-process switch (the same state the admin API writes)
  * secrets             VaultSecretStore when AURORA_VAULT_URL is set; EnvSecretStore (development only, opt-in,
                        rejected by validate_production_settings) otherwise
  * providers           registered ONLY when configured (AURORA_AI_PROVIDERS + AURORA_OPENAI_MODELS). An API key alone
                        never enables anything; with nothing configured the gateway has zero providers and every
                        external request is denied (`no_authorized_provider`).

Sessions are derived from the caller's bind (`db.get_bind()`), so the same code runs on the application engine and on
test engines. Nothing here ever logs or stores prompt/response text or secrets.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from aurora.ai_gateway.contracts import (
    CAP_STREAMING, CAP_STRUCTURED, CAP_TEXT, CAPABILITIES, GatewayDenied, ModelDescriptor, Pricing)
from aurora.ai_gateway.gateway import GATEWAY_PRINCIPAL, AIGateway
from aurora.ai_gateway.ports import (
    BUDGET_KEYS, AuditDecision, BudgetDenied, Reservation, TenantAIPolicy, UsageRecord, manifest_registry_lookup)
from aurora.ai_gateway.purposes import DEFAULT_PURPOSES, PurposeSpec
from aurora.model_registry import PromptVersion
from aurora.retrieval import Classification
from aurora.trust_deploy import SecretStore, SecretStoreError, SecretValue

from app.config import settings
from app.enterprise_core import append_audit_event
from app.kernel_stores import _Base, _insert
from app.models import AIBudgetCounter, AIPromptVersion, AITenantPolicy, AIUsageRecord, Company, Task
from app.problem import get_correlation_id

log = logging.getLogger("ai_business_os.ai_gateway")

PROVIDER_SECRET_PATH = "ai/providers/{provider}/api_key"
EXTERNAL_PURPOSES = ("planning", "task_output", "software_codegen", "software_repair", "engineering_analysis")
# software_repair is registered (so a tenant policy can name it) but is not an active capability in Phase 2.
PURPOSES: Mapping[str, PurposeSpec] = {
    **DEFAULT_PURPOSES,
    "software_repair": PurposeSpec(frozenset({CAP_TEXT, CAP_STRUCTURED}), 6144),
    # Phase 3 Engineering Intelligence: task-scoped, structured output; a tenant policy must name it explicitly (deny by default)
    "engineering_analysis": PurposeSpec(frozenset({CAP_TEXT, CAP_STRUCTURED}), 4096, task_scoped=True),
}
EXTERNAL_CEILINGS = ("PUBLIC", "INTERNAL", "CONFIDENTIAL")        # RESTRICTED is never externally allowed


# --------------------------------------------------------------------------------------------------- model config
class ModelConfigError(ValueError):
    """Invalid AURORA_*_MODELS configuration. Messages never include secrets."""


_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-/]{0,119}$")


def _num(value: Any, name: str, *, integer: bool = False, positive: bool = False, allow_none: bool = True) -> Any:
    if value is None:
        if allow_none:
            return None
        raise ModelConfigError(f"{name} is required")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or (integer and not isinstance(value, int)):
        raise ModelConfigError(f"{name} must be a number")
    if value != value or value in (float("inf"), float("-inf")) or value < 0 or (positive and value == 0):
        raise ModelConfigError(f"{name} must be {'positive' if positive else 'non-negative'}")
    return value


def parse_model_descriptors(provider_id: str, raw: str) -> tuple[ModelDescriptor, ...]:
    """Parse the JSON list of model descriptors of an EXTERNAL provider. Pricing is configuration, not truth: it is
    only used for budgets/cost estimates; unknown pricing is allowed (cost-limited budgets then refuse the model)."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise ModelConfigError("not valid JSON") from None
    if not isinstance(data, list) or not data or len(data) > 20:
        raise ModelConfigError("must be a JSON list of 1-20 model objects")
    out: list[ModelDescriptor] = []
    seen: set[str] = set()
    for i, m in enumerate(data):
        if not isinstance(m, dict):
            raise ModelConfigError(f"item {i} must be an object")
        extra = set(m) - {"model_id", "model_version", "context_window", "max_output_tokens", "capabilities",
                          "quality_tier", "pricing", "data_handling"}
        if extra:
            raise ModelConfigError(f"item {i}: unknown keys {sorted(extra)}")
        mid = m.get("model_id")
        if not isinstance(mid, str) or not _MODEL_ID.match(mid) or mid in seen:
            raise ModelConfigError(f"item {i}: invalid or duplicate model_id")
        seen.add(mid)
        caps = m.get("capabilities", [CAP_TEXT, CAP_STRUCTURED, CAP_STREAMING])
        if not isinstance(caps, list) or not caps or not set(caps) <= CAPABILITIES:
            raise ModelConfigError(f"item {i}: capabilities must be a non-empty subset of {sorted(CAPABILITIES)}")
        pr = m.get("pricing") or {}
        if not isinstance(pr, dict) or set(pr) - {"currency", "input_per_mtok", "output_per_mtok", "cached_input_per_mtok"}:
            raise ModelConfigError(f"item {i}: invalid pricing")
        cur = pr.get("currency", "USD")
        if not isinstance(cur, str) or not re.match(r"^[A-Z]{3}$", cur):
            raise ModelConfigError(f"item {i}: pricing.currency must be a 3-letter code")
        dh = m.get("data_handling") or {}
        if not isinstance(dh, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in dh.items()):
            raise ModelConfigError(f"item {i}: data_handling must map strings to strings")
        tier = m.get("quality_tier", "standard")
        if tier not in ("standard", "high"):
            raise ModelConfigError(f"item {i}: quality_tier must be standard or high")
        version = m.get("model_version")
        if version is not None and not isinstance(version, str):
            raise ModelConfigError(f"item {i}: model_version must be a string")
        out.append(ModelDescriptor(
            provider_id=provider_id, model_id=mid, model_version=version, location="external",
            capabilities=frozenset(caps),
            context_window=_num(m.get("context_window"), "context_window", integer=True, positive=True),
            max_output_tokens=_num(m.get("max_output_tokens"), "max_output_tokens", integer=True, positive=True),
            data_handling=dict(dh),
            pricing=Pricing(currency=cur,
                            input_per_mtok=_num(pr.get("input_per_mtok"), "pricing.input_per_mtok"),
                            output_per_mtok=_num(pr.get("output_per_mtok"), "pricing.output_per_mtok"),
                            cached_input_per_mtok=_num(pr.get("cached_input_per_mtok"), "pricing.cached_input_per_mtok")),
            config_requirements=(PROVIDER_SECRET_PATH.format(provider=provider_id),), quality_tier=tier))
    return tuple(out)


_PROVIDER_CACHE: dict[tuple, dict[str, Any]] = {}
_PROVIDER_LOCK = threading.Lock()


def build_providers(config=settings) -> dict[str, Any]:
    """Adapters for the explicitly configured providers only. Raises ModelConfigError on invalid configuration
    (the caller treats that as 'no providers': fail closed). Adapters are stateless and cached per configuration."""
    ids = tuple(p.strip().lower() for p in config.aurora_ai_providers.split(",") if p.strip())
    if not ids:
        return {}
    key = (ids, config.aurora_openai_models, config.aurora_openai_base_url, config.aurora_openai_organization)
    with _PROVIDER_LOCK:
        cached = _PROVIDER_CACHE.get(key)
        if cached is not None:
            return dict(cached)
        providers: dict[str, Any] = {}
        for pid in ids:
            if pid == "openai":
                from aurora.ai_gateway.providers.openai_adapter import OpenAIAdapter
                providers[pid] = OpenAIAdapter(
                    parse_model_descriptors("openai", config.aurora_openai_models),
                    base_url=config.aurora_openai_base_url.strip() or None,
                    organization=config.aurora_openai_organization.strip() or None)
            else:
                raise ModelConfigError(f"unknown provider {pid!r}")
        _PROVIDER_CACHE.clear()
        _PROVIDER_CACHE[key] = providers
        return dict(providers)


# ------------------------------------------------------------------------------------------------------- secrets
class EnvSecretStore:
    """DEVELOPMENT ONLY secret store: serves ai/providers/openai/api_key from OPENAI_API_KEY and only to the
    gateway's own principal. Enabled only by AURORA_AI_ENV_SECRETS=true; production validation rejects that."""

    def get(self, path: str, *, principal: str) -> SecretValue:
        if principal != GATEWAY_PRINCIPAL or path != PROVIDER_SECRET_PATH.format(provider="openai"):
            raise SecretStoreError("secret access denied or not found")
        value = (settings.openai_api_key or "").strip()
        if not value:
            raise SecretStoreError("secret access denied or not found")
        return SecretValue(value)

    def __repr__(self) -> str:
        return "EnvSecretStore(dev-only)"


class _NoSecrets:
    def get(self, path: str, *, principal: str) -> SecretValue:
        raise SecretStoreError("secret access denied or not found")


def build_secret_store(config=settings) -> SecretStore:
    if config.aurora_vault_url.strip():
        from aurora.trust_adapters import VaultSecretStore
        return VaultSecretStore(config.aurora_vault_url.strip(), config.aurora_vault_token.strip() or None,
                                mount=config.aurora_vault_mount or "secret",
                                namespace=config.aurora_vault_namespace.strip() or None)
    if config.aurora_ai_env_secrets and config.environment.lower() not in {"production", "prod"}:
        return EnvSecretStore()
    return _NoSecrets()


# ------------------------------------------------------------------------------------------------ helpers / ports
def _org(tenant_id: Any) -> int | None:
    try:
        v = int(str(tenant_id))
    except (TypeError, ValueError):
        return None
    return v if 0 < v < 2**31 else None


def policy_to_dict(p: TenantAIPolicy) -> dict[str, Any]:
    return {"external_enabled": bool(p.external_enabled),
            "max_external_classification": Classification(p.max_external_classification).name,
            "allowed_providers": list(p.allowed_providers), "allowed_purposes": list(p.allowed_purposes),
            "redact_pii_external": bool(p.redact_pii_external), "block_on_injection": bool(p.block_on_injection),
            "budgets": {k: p.budgets.get(k) for k in BUDGET_KEYS}}


def policy_from_dict(d: Mapping[str, Any]) -> TenantAIPolicy:
    """Strict parse; anything unexpected raises (the gateway then denies with policy_evaluation_failed)."""
    ceiling = Classification[str(d["max_external_classification"]).upper()]
    if ceiling > Classification.CONFIDENTIAL:
        raise ValueError("RESTRICTED can never be externally allowed")
    b = d.get("budgets") or {}
    return TenantAIPolicy(
        external_enabled=bool(d["external_enabled"]), max_external_classification=ceiling,
        allowed_providers=tuple(str(x) for x in d.get("allowed_providers", ())),
        allowed_purposes=tuple(str(x) for x in d.get("allowed_purposes", ())),
        redact_pii_external=bool(d.get("redact_pii_external", True)),
        block_on_injection=bool(d.get("block_on_injection", True)),
        budgets={k: (None if b.get(k) is None else float(b[k])) for k in BUDGET_KEYS})


class PgPolicyStore(_Base):
    """PolicyStore on ai_tenant_policies. Read in a tenant-scoped transaction every time (no cache)."""

    def get(self, tenant_id: str) -> TenantAIPolicy | None:
        org = _org(tenant_id)
        if org is None:
            return None
        with self._tx(str(org)) as s:
            row = s.execute(select(AITenantPolicy.policy_json).where(AITenantPolicy.organization_id == org)).first()
        return None if row is None else policy_from_dict(json.loads(row[0]))


class PgBudgetLedger(_Base):
    """BudgetLedger on ai_budget_counters. Every operation is one short transaction that locks the counter rows
    (tenant row first, then task row: a global order, so no deadlocks) and commits immediately."""

    @staticmethod
    def _ensure(s: Session, org: int, scope: str, key: str, period: str) -> None:
        t = AIBudgetCounter.__table__
        s.execute(_insert(s, t).values(
            organization_id=org, scope=scope, scope_key=key, period=period, reserved_tokens=0, used_tokens=0,
            reserved_cost=0.0, used_cost=0.0, updated_at=datetime.now(timezone.utc)
        ).on_conflict_do_nothing(index_elements=[t.c.organization_id, t.c.scope, t.c.scope_key, t.c.period]))

    @staticmethod
    def _lock(s: Session, org: int, scope: str, key: str, period: str) -> AIBudgetCounter:
        return s.execute(select(AIBudgetCounter).where(
            AIBudgetCounter.organization_id == org, AIBudgetCounter.scope == scope,
            AIBudgetCounter.scope_key == key, AIBudgetCounter.period == period).with_for_update()).scalar_one()

    @staticmethod
    def _scopes(r: Reservation) -> list[tuple[str, str, str]]:
        return [("tenant", "", r.period)] + ([("task", r.task_key, "")] if r.task_key else [])

    def reserve(self, *, tenant_id: str, task_key: str | None, period: str, tokens: int, cost: float | None,
                limits: Mapping[str, float | None]) -> Reservation:
        org = _org(tenant_id)
        if org is None or tokens < 0 or (cost is not None and cost < 0) or len(period) > 10 \
                or (task_key is not None and len(task_key) > 100):
            raise BudgetDenied("budget_exceeded")
        t_tok, t_cost = limits.get("tenant_monthly_tokens"), limits.get("tenant_monthly_cost")
        k_tok, k_cost = limits.get("task_tokens"), limits.get("task_cost")
        if any(x is not None for x in (t_cost, k_cost if task_key else None)) and cost is None:
            raise BudgetDenied("cost_unverifiable")
        c = cost or 0.0
        res = Reservation(str(uuid.uuid4()), str(org), task_key, period, int(tokens), cost)
        with self._tx(str(org)) as s:
            scopes = self._scopes(res)
            for sc in scopes:
                self._ensure(s, org, *sc)
            rows = [self._lock(s, org, *sc) for sc in scopes]
            tenant, task = rows[0], (rows[1] if len(rows) > 1 else None)
            if t_tok is not None and tenant.used_tokens + tenant.reserved_tokens + tokens > t_tok:
                raise BudgetDenied("budget_exceeded")
            if t_cost is not None and tenant.used_cost + tenant.reserved_cost + c > t_cost + 1e-12:
                raise BudgetDenied("budget_exceeded")
            if task is not None:
                if k_tok is not None and task.used_tokens + task.reserved_tokens + tokens > k_tok:
                    raise BudgetDenied("budget_exceeded")
                if k_cost is not None and task.used_cost + task.reserved_cost + c > k_cost + 1e-12:
                    raise BudgetDenied("budget_exceeded")
            now = datetime.now(timezone.utc)
            for row in rows:
                row.reserved_tokens += int(tokens)
                row.reserved_cost += c
                row.updated_at = now
        return res

    def _move(self, r: Reservation, *, used_tokens: int, used_cost: float) -> None:
        org = _org(r.tenant_id)
        if org is None:
            return
        with self._tx(str(org)) as s:
            now = datetime.now(timezone.utc)
            for sc in self._scopes(r):
                row = self._lock(s, org, *sc)
                row.reserved_tokens = max(0, row.reserved_tokens - r.tokens)
                row.reserved_cost = max(0.0, row.reserved_cost - (r.cost or 0.0))
                row.used_tokens += used_tokens
                row.used_cost += used_cost
                row.updated_at = now

    def settle(self, reservation: Reservation, *, tokens: int, cost: float | None) -> None:
        self._move(reservation, used_tokens=max(0, int(tokens)),
                   used_cost=max(0.0, cost if cost is not None else (reservation.cost or 0.0)))

    def release(self, reservation: Reservation) -> None:
        self._move(reservation, used_tokens=0, used_cost=0.0)


class DbTaskResolver(_Base):
    """TaskResolver: the task must exist in that organization. The returned key is the budget key."""

    def resolve(self, tenant_id: str, task_id: int) -> str | None:
        org = _org(tenant_id)
        if org is None or isinstance(task_id, bool) or not isinstance(task_id, int) or not 0 < task_id < 2**31:
            return None
        with self._tx(str(org)) as s:
            found = s.execute(select(Task.id).where(Task.company_id == org, Task.id == task_id)).first()
        return f"task:{task_id}" if found else None


# ---------------------------------------------------------------------------------------------- evidence (usage+audit)
class _Facade:
    def __init__(self, fn: Callable[[Any], None]) -> None:
        self.record = fn


def _emit_metrics(d: AuditDecision, u: UsageRecord | None) -> None:
    """Telemetry only. A metric failure must never change the outcome of a request (nor allow one)."""
    try:
        from app.metrics import AI_DENIALS, AI_REQUEST_SECONDS, AI_REQUESTS, AI_TOKENS
        AI_REQUESTS.labels(d.provider or "none", d.model or "none", d.purpose[:40], d.outcome,
                           d.effective_classification).inc()
        if d.outcome != "allowed":
            AI_DENIALS.labels(d.code[:60]).inc()
        if u is not None:
            if u.input_tokens:
                AI_TOKENS.labels("input").inc(u.input_tokens)
            if u.output_tokens:
                AI_TOKENS.labels("output").inc(u.output_tokens)
            if d.outcome == "allowed" and u.latency_ms is not None:
                AI_REQUEST_SECONDS.labels(d.provider or "none", d.purpose[:40]).observe(u.latency_ms / 1000.0)
    except Exception:  # noqa: BLE001
        log.debug("AI metrics emission failed", exc_info=True)


class PgEvidenceSink(_Base):
    """UsageSink + AuditSink in one: the gateway records usage first and the decision second for the same request;
    this sink stages the usage and writes `ai_usage_records` and the chained audit event in ONE transaction of its own
    (own session: it commits even if the caller's transaction rolls back later). Metadata only.
    A request that cannot be attributed to an existing organization has no chain to write to: it is logged (code and
    purpose only) and dropped; it can never have been dispatched (no policy exists for an unknown tenant)."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        super().__init__(session_factory)
        self._pending: dict[str, UsageRecord] = {}
        self._lock = threading.Lock()
        self.usage = _Facade(self._stage)
        self.audit = _Facade(self._write)

    def _stage(self, u: UsageRecord) -> None:
        with self._lock:
            if len(self._pending) > 10_000:
                self._pending.clear()
            self._pending[u.request_id] = u

    def _write(self, d: AuditDecision) -> None:
        with self._lock:
            u = self._pending.pop(d.request_id, None)
        _emit_metrics(d, u)
        org = _org(d.tenant_id)
        if org is None:
            log.warning("AI evidence dropped: unattributable tenant (code=%s purpose=%s)", d.code[:60], d.purpose[:40])
            return
        total = None if u is None or u.input_tokens is None or u.output_tokens is None \
            else int(u.input_tokens) + int(u.output_tokens)
        actor = None
        if d.principal.startswith("user:") and d.principal[5:].isdigit():
            actor = int(d.principal[5:])
        details = {
            "request_id": d.request_id, "principal": d.principal, "purpose": d.purpose, "outcome": d.outcome,
            "code": d.code, "reason": d.reason, "classification_declared": d.declared_classification,
            "classification_effective": d.effective_classification, "provider": d.provider, "model": d.model,
            "location": d.location, "prompt": dict(d.prompt), "redactions": dict(d.redactions),
            "injection_flagged": d.injection_flagged, "routing_reasons": list(d.routing_reasons),
            "task_id": d.task_id, "execution_id": d.execution_id, "agent_id": d.agent_id, "trace_id": d.trace_id,
            "input_tokens": getattr(u, "input_tokens", None), "output_tokens": getattr(u, "output_tokens", None),
            "usage_source": getattr(u, "usage_source", "none"), "cost_estimated": getattr(u, "cost_estimated", None),
            "currency": getattr(u, "currency", None), "latency_ms": getattr(u, "latency_ms", None),
            "attempts": getattr(u, "attempts", 0)}
        with self._tx(str(org)) as s:
            if s.execute(select(Company.id).where(Company.id == org)).first() is None:
                log.warning("AI evidence dropped: unknown organization (code=%s)", d.code[:60])
                return
            task_id = d.task_id
            if task_id is not None and s.execute(
                    select(Task.id).where(Task.company_id == org, Task.id == task_id)).first() is None:
                task_id = None                      # e.g. task_not_in_tenant: keep the evidence, drop the dangling FK
            s.add(AIUsageRecord(
                request_id=d.request_id[:64], organization_id=org, task_id=task_id,
                execution_id=(d.execution_id or None) and str(d.execution_id)[:100], agent_id=d.agent_id,
                principal=d.principal[:250], purpose=d.purpose[:60], provider=d.provider, model=d.model,
                location=d.location, classification_declared=d.declared_classification,
                classification_effective=d.effective_classification,
                decision="denied" if d.outcome == "denied" else "allowed",
                outcome="success" if d.outcome == "allowed" else d.outcome,
                error_category=None if d.outcome == "allowed" else d.code[:60],
                input_tokens=getattr(u, "input_tokens", None), output_tokens=getattr(u, "output_tokens", None),
                total_tokens=total, cached_tokens=getattr(u, "cached_input_tokens", None), usage_source=getattr(u, "usage_source", "none"),
                cost_estimated=getattr(u, "cost_estimated", None), cost_reported=getattr(u, "cost_reported", None),
                currency=getattr(u, "currency", None), latency_ms=getattr(u, "latency_ms", None),
                attempts=int(getattr(u, "attempts", 0) or 0), trace_id=(d.trace_id or "")[:100]))
            s.flush()
            append_audit_event(s, org, actor, f"ai.request.{d.outcome}", "ai_request", d.request_id, details)


# ------------------------------------------------------------------------------------------------------ prompts
class PgPromptStore(_Base):
    """PromptStore on ai_prompt_versions (platform-wide). The database refuses any change to an approved version other
    than approved -> retired."""

    @staticmethod
    def _row(v: PromptVersion) -> dict[str, Any]:
        j = lambda x: None if x is None else json.dumps(x, sort_keys=True)   # noqa: E731
        return dict(name=v.name, version=v.version, text=v.text, model_id=v.model_id, owner=v.owner, digest=v.digest,
                    registered_by=v.registered_by, agent_id=v.agent_id,
                    model_requirements_json=json.dumps(list(v.model_requirements)),
                    input_schema_json=j(v.input_schema), output_schema_json=j(v.output_schema),
                    classification_floor=v.classification_floor, injection_notes=v.injection_notes, status=v.status,
                    approved_by=v.approved_by, approved_at=v.approved_at, eval_score=v.eval_score,
                    eval_dataset_digest=v.eval_dataset_digest)

    def save(self, v: PromptVersion) -> None:
        t = AIPromptVersion.__table__
        vals = self._row(v)
        with self._tx() as s:
            ins = _insert(s, t).values(created_at=datetime.now(timezone.utc), **vals)
            s.execute(ins.on_conflict_do_update(
                index_elements=[t.c.name, t.c.version],
                set_={k: x for k, x in vals.items() if k not in ("name", "version")}))

    def load_all(self) -> list[PromptVersion]:
        with self._tx() as s:
            rows = s.execute(select(AIPromptVersion).order_by(AIPromptVersion.name, AIPromptVersion.version)).scalars().all()
        ld = lambda x: None if x is None else json.loads(x)   # noqa: E731
        return [PromptVersion(
            r.name, r.version, r.text, r.model_id, r.owner, r.digest, r.registered_by, agent_id=r.agent_id,
            model_requirements=tuple(json.loads(r.model_requirements_json)), input_schema=ld(r.input_schema_json),
            output_schema=ld(r.output_schema_json), classification_floor=r.classification_floor,
            injection_notes=r.injection_notes, status=r.status, approved_by=r.approved_by, approved_at=r.approved_at,
            eval_score=r.eval_score, eval_dataset_digest=r.eval_dataset_digest) for r in rows]


# -------------------------------------------------------------------------------------------------- kill switch
class _KernelKillSwitch:
    """The emergency-stop state the admin API writes: kernel_kill_switches when the kernel is persistent, the kernel's
    in-process switch otherwise. The kernel is resolved lazily on every call; any failure propagates and the gateway
    denies (`kill_switch_unavailable`)."""

    def __init__(self, session_factory: Callable[[], Session], kernel_provider: Callable[[], Any]) -> None:
        self._factory = session_factory
        self._kernel = kernel_provider

    def _store(self):
        kernel = self._kernel()
        if getattr(kernel, "stores", None) is not None:
            from app.kernel_stores import PgKillSwitchStore
            return PgKillSwitchStore(self._factory), None
        return None, kernel

    def is_global(self) -> bool:
        store, kernel = self._store()
        if store is not None:
            return bool(store.is_global())
        return any(bool(gw._kill.is_global()) for gw in list(kernel._gateways.values()))

    def is_tenant(self, tenant_id: str) -> bool:
        store, kernel = self._store()
        if store is not None:
            return bool(store.is_tenant(str(tenant_id)))
        org = _org(tenant_id)
        return False if org is None else bool(kernel.memory_tenant_kill_active(org))


# ---------------------------------------------------------------------------------------------------------- factory
def session_factory_for(db: Session | None) -> Callable[[], Session]:
    if db is not None:
        return sessionmaker(bind=db.get_bind(), autoflush=False, expire_on_commit=False)
    from app.db import SessionLocal
    return SessionLocal


def _default_kernel() -> Any:
    from app.agent_kernel import get_agent_kernel
    return get_agent_kernel()


def build_gateway(db: Session | None = None, *, config=settings, kernel_provider: Callable[[], Any] | None = None,
                  providers: Mapping[str, Any] | None = None, secret_store: Any = None,
                  prompt_registry: Any = None) -> AIGateway:
    """A gateway wired to the production ports. Cheap: build one per request/call (providers are cached). Invalid
    provider configuration yields a gateway with NO providers (every external request is denied)."""
    factory = session_factory_for(db)
    kp = kernel_provider or _default_kernel
    if providers is None:
        try:
            providers = build_providers(config)
        except Exception:  # noqa: BLE001 - fail closed, never fail open
            log.error("AI provider configuration invalid; gateway has no providers")
            providers = {}
    evidence = PgEvidenceSink(factory)
    return AIGateway(
        providers, policy_store=PgPolicyStore(factory), kill_switch=_KernelKillSwitch(factory, kp),
        budget=PgBudgetLedger(factory), usage_sink=evidence.usage, audit_sink=evidence.audit,
        secret_store=secret_store if secret_store is not None else build_secret_store(config),
        prompt_registry=prompt_registry,
        manifest_lookup=lambda agent_id, version: manifest_registry_lookup(kp().manifests)(agent_id, version),
        task_resolver=DbTaskResolver(factory), purposes=PURPOSES)


# ------------------------------------------------------------------------------------------ call-site helpers
def gateway_http_error(d: GatewayDenied, gateway: AIGateway) -> tuple[int, dict[str, Any]]:
    """HTTP status + body for a controlled refusal. No provider registered at all => the legacy `external_ai_disabled`."""
    code = d.code
    base = {"gateway_code": code, "request_id": d.request_id}
    if code in ("no_authorized_provider", "provider_not_configured") and not gateway.describe_providers():
        return 503, {"code": "external_ai_disabled", "message":
                     "External AI model execution is disabled; no AI provider is configured", **base}
    if code in ("kill_switch_active", "kill_switch_unavailable"):
        return 503, {"code": code, "message": "AI model access is stopped by the emergency stop", **base}
    if code in ("budget_exceeded", "cost_unverifiable", "session_budget_exceeded"):
        return 429, {"code": code, "message": "The AI budget does not allow this request", **base}
    if code == "prompt_injection_detected":
        return 422, {"code": code, "message": "The text was blocked by prompt-injection screening", **base}
    if code == "task_not_in_tenant":
        return 404, {"code": code, "message": "Task not found in this organization", **base}
    if code in ("provider_error", "malformed_model_output", "response_too_large", "internal_error",
                "evidence_unavailable"):
        return 502, {"code": code, "message": "The AI request failed", **base}
    return 403, {"code": "ai_not_authorized", "message":
                 "This request is not authorised for AI model processing by the organization's AI policy", **base}


def provenance_summary(prov: Mapping[str, Any]) -> dict[str, Any]:
    """Compact, content-free provenance stored with task comments / audit (never keys, never text)."""
    u = prov.get("usage") or {}
    return {"request_id": prov.get("request_id"), "provider": prov.get("provider"), "model": prov.get("model"),
            "model_version": prov.get("model_version"), "location": prov.get("location"),
            "prompt": prov.get("prompt"), "purpose": prov.get("purpose"),
            "classification": (prov.get("classification") or {}).get("effective"),
            "redaction_counts": prov.get("redaction_counts") or {},
            "usage": {"input_tokens": u.get("input_tokens"), "output_tokens": u.get("output_tokens"),
                      "source": u.get("source")},
            "cost_estimated": prov.get("cost_estimated"), "currency": prov.get("currency"),
            "latency_ms": prov.get("latency_ms")}
