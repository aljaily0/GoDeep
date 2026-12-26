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
import contextlib
import contextvars
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from aurora.ai_gateway.contracts import (
    CAP_STREAMING, CAP_STRUCTURED, CAP_TEXT, CAPABILITIES, GatewayDenied, ModelDescriptor, Pricing)
from aurora.ai_gateway.egress import EgressFirewall, EgressPolicy
from aurora.ai_gateway.gateway import GATEWAY_PRINCIPAL, AIGateway
from aurora.ai_gateway.health import ProviderHealthRegistry
from aurora.ai_gateway.response_firewall import ResponseFirewall
from aurora.ai_gateway.ports import (
    BUDGET_KEYS, AuditDecision, BudgetDenied, Reservation, TenantAIPolicy, UsageRecord, manifest_registry_lookup)
from aurora.ai_gateway.purposes import DEFAULT_PURPOSES, PurposeSpec
from aurora.model_registry import PromptVersion
from aurora.retrieval import Classification
from aurora.trust_deploy import SecretStore, SecretStoreError, SecretValue

from app.config import settings
from app.enterprise_core import append_audit_event
from app.kernel_stores import _Base, _insert
from app.models import (
    AIBudgetCounter, AIEgressAudit, AIEgressPolicy, AIModelApproval, AIPromptVersion, AIProviderGlobalControl,
    AIProviderTenantControl, AITenantPolicy, AIUsageRecord, Company, EngineeringRepository, Project, Task)
from app.problem import get_correlation_id

log = logging.getLogger("ai_business_os.ai_gateway")

PROVIDER_SECRET_PATH = "ai/providers/{provider}/api_key"
EXTERNAL_PURPOSES = ("public_knowledge",)          # the only purpose that may reach an external provider (kernel rule)
# Owner security directive: private source code never reaches an external provider. These purposes are LOCAL-ONLY: a stored or
# submitted tenant policy can never allow them externally (dropped when the policy is loaded, so routing.external_allowed
# denies every external model with "purpose_not_allowed_externally"); with no local model the gateway denies (fail closed).
# Owner directive (External Data Egress Firewall): EVERY purpose except public_knowledge is local-only.
LOCAL_ONLY_PURPOSES = ("planning", "task_output", "software_codegen", "software_repair", "summarization", "classification",
                       "chat", "engineering_analysis", "engineering_codegen", "egress_normalization")
# software_repair is registered (so a tenant policy can name it) but is not an active capability in Phase 2.
PURPOSES: Mapping[str, PurposeSpec] = {
    **DEFAULT_PURPOSES,
    "software_repair": PurposeSpec(frozenset({CAP_TEXT, CAP_STRUCTURED}), 6144),
    # Phase 3 Engineering Intelligence: task-scoped, structured output, LOCAL-ONLY (see LOCAL_ONLY_PURPOSES)
    "engineering_analysis": PurposeSpec(frozenset({CAP_TEXT, CAP_STRUCTURED}), 4096, task_scoped=True),
    # Phase 4+5 governed code generation (structured change set): task-scoped and LOCAL-ONLY (see LOCAL_ONLY_PURPOSES)
    # Heavy local generation: the ONLY purpose allowed a timeout above 300 s (up to 600 s, set per request from
    # settings.aurora_ai_codegen_timeout_seconds); a timeout is final (no automatic retry holding the local model again).
    "engineering_codegen": PurposeSpec(frozenset({CAP_TEXT, CAP_STRUCTURED}), 8192, task_scoped=True,
                                       max_timeout_seconds=600.0, retry_on_timeout=False),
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


def parse_model_descriptors(provider_id: str, raw: str, location: str = "external") -> tuple[ModelDescriptor, ...]:
    """Parse the JSON list of model descriptors of an EXTERNAL provider. Pricing is configuration, not truth: it is
    only used for budgets/cost estimates; unknown pricing is allowed (cost-limited budgets then refuse the model).
    ``location="local"`` (the loopback provider) needs no API key and carries no secret path."""
    if location not in ("external", "local"):
        raise ModelConfigError("invalid location")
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
            provider_id=provider_id, model_id=mid, model_version=version, location=location,
            capabilities=frozenset(caps),
            context_window=_num(m.get("context_window"), "context_window", integer=True, positive=True),
            max_output_tokens=_num(m.get("max_output_tokens"), "max_output_tokens", integer=True, positive=True),
            data_handling=dict(dh),
            pricing=Pricing(currency=cur,
                            input_per_mtok=_num(pr.get("input_per_mtok"), "pricing.input_per_mtok"),
                            output_per_mtok=_num(pr.get("output_per_mtok"), "pricing.output_per_mtok"),
                            cached_input_per_mtok=_num(pr.get("cached_input_per_mtok"), "pricing.cached_input_per_mtok")),
            config_requirements=(() if location == "local" else (PROVIDER_SECRET_PATH.format(provider=provider_id),)),
            quality_tier=tier))
    return tuple(out)


_HOSTED = {"gemini": "GeminiAdapter", "groq": "GroqAdapter", "openrouter": "OpenRouterAdapter"}
_PROVIDER_CACHE: dict[tuple, dict[str, Any]] = {}
_PROVIDER_LOCK = threading.Lock()


def build_providers(config=settings) -> dict[str, Any]:
    """Adapters for the explicitly configured providers only. Raises ModelConfigError on invalid configuration
    (the caller treats that as 'no providers': fail closed). Adapters are stateless and cached per configuration."""
    ids = tuple(p.strip().lower() for p in config.aurora_ai_providers.split(",") if p.strip())
    if not ids:
        return {}
    key = (ids, config.aurora_openai_models, config.aurora_openai_base_url, config.aurora_openai_organization,
           config.aurora_gemini_models, config.aurora_groq_models, config.aurora_openrouter_models,
           config.aurora_local_ai_models, config.aurora_local_ai_base_url)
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
            elif pid in _HOSTED:
                import importlib
                mod = importlib.import_module("aurora.ai_gateway.providers.hosted")
                raw = getattr(config, f"aurora_{pid}_models")
                # official base URL only: the hosted adapters pin it, nothing here can redirect them
                providers[pid] = getattr(mod, _HOSTED[pid])(parse_model_descriptors(pid, raw))
            elif pid == "local":
                from aurora.ai_gateway.providers.local_adapter import LocalOpenAICompatibleAdapter
                providers[pid] = LocalOpenAICompatibleAdapter(
                    parse_model_descriptors("local", config.aurora_local_ai_models, location="local"),
                    base_url=config.aurora_local_ai_base_url)
            else:
                raise ModelConfigError(f"unknown provider {pid!r}")
        _PROVIDER_CACHE.clear()
        _PROVIDER_CACHE[key] = providers
        return dict(providers)


# ------------------------------------------------------------------------------------------------------- secrets
_ENV_KEYS = {"openai": "openai_api_key", "gemini": "gemini_api_key", "groq": "groq_api_key",
             "openrouter": "openrouter_api_key"}


class EnvSecretStore:
    """DEVELOPMENT ONLY secret store: serves ai/providers/<openai|gemini|groq|openrouter>/api_key from the matching *_API_KEY and only to the
    gateway's own principal. Enabled only by AURORA_AI_ENV_SECRETS=true; production validation rejects that."""

    def get(self, path: str, *, principal: str) -> SecretValue:
        attr = next((a for p, a in _ENV_KEYS.items() if path == PROVIDER_SECRET_PATH.format(provider=p)), None)
        if principal != GATEWAY_PRINCIPAL or attr is None:
            raise SecretStoreError("secret access denied or not found")
        value = (getattr(settings, attr, "") or "").strip()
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
        allowed_purposes=tuple(str(x) for x in d.get("allowed_purposes", ()) if str(x) not in LOCAL_ONLY_PURPOSES),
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
            e = d.egress
            if e:
                # Egress evidence: the normalized public query (only when allowed), its hash and the detector names.
                # The private original text is never part of AuditDecision.egress, so it can never be stored here.
                s.add(AIEgressAudit(
                    organization_id=org, kind="query", request_id=d.request_id[:64],
                    decision=str(e.get("decision") or "denied")[:30], category=e.get("category"),
                    normalized_query=e.get("normalized_query") if e.get("decision") == "allowed" else None,
                    query_sha256=e.get("query_sha256") or None, query_chars=e.get("query_chars"),
                    reasons=json.dumps(list(e.get("reasons") or [])[:20]),
                    detections=json.dumps(list(e.get("detections") or [])[:20]),
                    provider=e.get("provider"), host=e.get("host"),
                    policy_version=None if e.get("policy_version") is None else str(e.get("policy_version"))[:20],
                    actor_user_id=actor))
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


# ------------------------------------------------------------------------------------------------ AI governance wiring
# Process-wide provider health/breaker state: operator disable/enable and breaker state must persist across requests
# (build_gateway runs per request), so there is exactly one registry per process.
_HEALTH = ProviderHealthRegistry()


def get_health_registry() -> ProviderHealthRegistry:
    return _HEALTH


_DISABLED_EGRESS = EgressPolicy()                    # enabled=False: every external request is denied


def _loads_list(raw: Any) -> list:
    try:
        v = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return v if isinstance(v, list) else []


class _TenantView:
    """Per-call, tenant-scoped, lazily loaded governance state: the tenant's egress policy, private terms and model
    approvals. Every read is a short tenant-scoped transaction; ANY error fails closed (disabled policy / not approved)."""

    def __init__(self, factory: Callable[[], Session], config: Any, tenant_id: Any) -> None:
        self.tenant_id = None if tenant_id is None else str(tenant_id)
        self.org = _org(tenant_id)
        self._base = _Base(factory)
        self._config = config
        self._policy: EgressPolicy | None = None
        self._terms: tuple[str, ...] | None = None
        self._approved: dict[tuple[str, str], bool] = {}
        self._blocked: dict[str, bool] = {}

    def _row(self):
        with self._base._tx(str(self.org)) as s:
            r = s.execute(select(AIEgressPolicy).where(AIEgressPolicy.organization_id == self.org)).scalar_one_or_none()
            if r is None:
                return None
            return {"enabled": bool(r.enabled), "cats": _loads_list(r.allowed_categories), "max": int(r.max_query_chars),
                    "providers": _loads_list(r.allowed_providers), "hosts": _loads_list(r.allowed_url_hosts),
                    "terms": _loads_list(r.private_terms)}

    @property
    def policy(self) -> EgressPolicy:
        if self._policy is None:
            self._policy = _DISABLED_EGRESS
            if self.org is not None:
                try:
                    row = self._row()
                    if row is not None:
                        # tenant AND platform switch: the master switch off => disabled whatever the tenant stored
                        on = row["enabled"] and bool(self._config.aurora_ai_external_egress_enabled)
                        self._policy = EgressPolicy(
                            enabled=on, allowed_categories=tuple(str(c) for c in row["cats"]),
                            max_query_chars=max(20, min(400, row["max"])),
                            allowed_providers=tuple(str(p) for p in row["providers"]),
                            allowed_url_hosts=tuple(str(h) for h in row["hosts"]),
                            private_terms=tuple(str(t) for t in row["terms"]))
                except Exception:  # noqa: BLE001 - fail closed
                    log.error("egress policy unreadable; treated as disabled")
                    self._policy = _DISABLED_EGRESS
        return self._policy

    def private_terms(self) -> tuple[str, ...]:
        """Organization name, repository names, project names (policy private_terms are added by the firewall policy)."""
        if self._terms is None:
            if self.org is None:
                raise ValueError("tenant required")
            with self._base._tx(str(self.org)) as s:
                names = [n for (n,) in s.execute(select(Company.name).where(Company.id == self.org))]
                names += [n for (n,) in s.execute(select(EngineeringRepository.name).where(
                    EngineeringRepository.organization_id == self.org))]
                names += [n for (n,) in s.execute(select(Project.name).where(Project.company_id == self.org))]
            self._terms = tuple(n for n in names if n)
        return self._terms

    def provider_blocked(self, provider_id: str) -> bool:
        """True when the provider is disabled GLOBALLY (Platform Operator) or for THIS tenant (Tenant Administrator).
        The two switches are independent: a tenant enable never lifts a global disable. Any error => blocked (fail closed)."""
        if provider_id not in self._blocked:
            blocked = True
            if self.org is not None:
                try:
                    with self._base._tx(str(self.org)) as s:
                        g = s.execute(select(AIProviderGlobalControl.disabled).where(
                            AIProviderGlobalControl.provider_id == provider_id)).scalar_one_or_none()
                        t = s.execute(select(AIProviderTenantControl.disabled).where(
                            AIProviderTenantControl.organization_id == self.org,
                            AIProviderTenantControl.provider_id == provider_id)).scalar_one_or_none()
                    blocked = bool(g) or bool(t)
                    # the durable table is authoritative: converge this process's advisory registry to it, so a disable or
                    # enable applied by ANOTHER worker is neither missed nor left as a stale local DISABLED
                    if bool(g) != (_HEALTH.state(provider_id).state.value == "DISABLED"):
                        (_HEALTH.disable if g else _HEALTH.enable)(provider_id)
                except Exception:  # noqa: BLE001 - unreadable control state => blocked (fail closed)
                    blocked = True
            self._blocked[provider_id] = blocked
        return self._blocked[provider_id]

    def approved(self, provider_id: str, model_id: str) -> bool:
        key = (provider_id, model_id)
        if key not in self._approved:
            ok = False
            if self.org is not None and not self.provider_blocked(provider_id):
                try:
                    with self._base._tx(str(self.org)) as s:
                        st = s.execute(select(AIModelApproval.status).where(
                            AIModelApproval.organization_id == self.org, AIModelApproval.provider_id == provider_id,
                            AIModelApproval.model_id == model_id)).scalar_one_or_none()
                    ok = st == "approved"
                except Exception:  # noqa: BLE001 - DB error => not approved (fail closed)
                    ok = False
            self._approved[key] = ok
        return self._approved[key]


_CURRENT: contextvars.ContextVar[_TenantView | None] = contextvars.ContextVar("aurora_ai_tenant_view", default=None)


@contextlib.contextmanager
def _tenant_scope(factory: Callable[[], Session], config: Any, tenant_id: Any):
    cur = _CURRENT.get()
    if cur is not None and cur.tenant_id == (None if tenant_id is None else str(tenant_id)):
        yield cur
        return
    view = _TenantView(factory, config, tenant_id)
    token = _CURRENT.set(view)
    try:
        yield view
    finally:
        _CURRENT.reset(token)


# A confirmed public-knowledge query is PINNED to the exact (provider, model) the user confirmed: while a pin is active, routing
# can only select that model (model_approved) and the Egress Firewall denies any other provider. No fallback, no re-routing.
_PIN: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar("aurora_ai_pinned_destination", default=None)


@contextlib.contextmanager
def pinned_destination(provider_id: str, model_id: str):
    token = _PIN.set((str(provider_id), str(model_id)))
    try:
        yield
    finally:
        _PIN.reset(token)


class GovernedEgressFirewall(EgressFirewall):
    """EgressFirewall whose policy and private terms are the CURRENT tenant's (resolved from the call's tenant id). Outside
    a tenant scope the policy is the disabled default (deny everything)."""

    def __init__(self, factory: Callable[[], Session], config: Any) -> None:
        self._factory, self._config = factory, config
        super().__init__(_DISABLED_EGRESS, private_terms_provider=self._terms_for)

    @property
    def policy(self) -> EgressPolicy:                   # type: ignore[override]
        v = _CURRENT.get()
        return v.policy if v is not None else _DISABLED_EGRESS

    @policy.setter
    def policy(self, value: EgressPolicy) -> None:      # the base constructor assigns it; the tenant policy wins
        return None

    def _terms_for(self, tenant_id: str) -> tuple[str, ...]:
        with _tenant_scope(self._factory, self._config, tenant_id) as v:
            return v.private_terms()

    def evaluate(self, text, *, tenant_id=None, **kw):
        with _tenant_scope(self._factory, self._config, tenant_id):
            return super().evaluate(text, tenant_id=tenant_id, **kw)

    def evaluate_call(self, call, *, tenant_id=None, **kw):
        with _tenant_scope(self._factory, self._config, tenant_id):
            pin = _PIN.get()
            if pin is not None and kw.get("provider_id") != pin[0]:
                return self._deny("", kw.get("category"), ("destination_not_confirmed",), ())
            return super().evaluate_call(call, tenant_id=tenant_id, **kw)


class GovernedGateway(AIGateway):
    """The production gateway: it cannot be constructed without an Egress Firewall, a Response Firewall, the shared health
    registry and a model-approval check, and every inference runs inside the caller's tenant scope."""

    def __init__(self, providers, *, factory: Callable[[], Session], config: Any, egress_firewall, response_firewall,
                 health, model_approved, **kw) -> None:
        if egress_firewall is None or response_firewall is None or health is None or model_approved is None:
            raise ValueError("a governed gateway requires egress firewall, response firewall, health and model approval")
        self._gov_factory, self._gov_config = factory, config
        super().__init__(providers, egress_firewall=egress_firewall, response_firewall=response_firewall,
                         health=health, model_approved=model_approved, **kw)

    def infer(self, req, *, session=None, cancel=None):
        with _tenant_scope(self._gov_factory, self._gov_config, getattr(req, "tenant_id", None)):
            return super().infer(req, session=session, cancel=cancel)
    # stream(): intentionally not scoped. Outside a tenant scope no model is approved and no external call is allowed,
    # so streaming fails closed (no caller streams today).

    def plan_destination(self, req) -> tuple[str, str, str]:
        """Dry run of the routing pipeline (kill switch, policy, classification, approvals, provider switches, health):
        the (provider, model, location) that infer() would use FIRST. Nothing is reserved, recorded or dispatched.
        Raises GatewayDenied exactly as infer() would when no candidate exists."""
        from aurora.ai_gateway.gateway import _Run
        with _tenant_scope(self._gov_factory, self._gov_config, getattr(req, "tenant_id", None)):
            run = _Run(req, self._clock())
            self._prepare(run, streaming=False)
            first = run.candidates[0]
            return first.provider_id, first.model_id, first.location


def build_gateway(db: Session | None = None, *, config=settings, kernel_provider: Callable[[], Any] | None = None,
                  providers: Mapping[str, Any] | None = None, secret_store: Any = None,
                  prompt_registry: Any = None) -> AIGateway:
    """A gateway wired to the production ports. Cheap: build one per request/call (providers are cached). Invalid
    provider configuration yields a gateway with NO providers (every external request is denied). ALWAYS installs the
    Egress Firewall (tenant policy AND platform switch), the Response Firewall, the process-wide health registry and the
    tenant model-approval check (fail closed on any error)."""
    factory = session_factory_for(db)
    kp = kernel_provider or _default_kernel
    if providers is None:
        try:
            providers = build_providers(config)
        except Exception:  # noqa: BLE001 - fail closed, never fail open
            log.error("AI provider configuration invalid; gateway has no providers")
            providers = {}
    evidence = PgEvidenceSink(factory)

    def model_approved(provider_id: str, model_id: str) -> bool:
        v = _CURRENT.get()
        pin = _PIN.get()
        if pin is not None and pin != (provider_id, model_id):
            return False
        return bool(v is not None and v.approved(provider_id, model_id))

    return GovernedGateway(
        providers, factory=factory, config=config,
        egress_firewall=GovernedEgressFirewall(factory, config), response_firewall=ResponseFirewall(),
        health=_HEALTH, model_approved=model_approved,
        policy_store=PgPolicyStore(factory), kill_switch=_KernelKillSwitch(factory, kp),
        budget=PgBudgetLedger(factory), usage_sink=evidence.usage, audit_sink=evidence.audit,
        secret_store=secret_store if secret_store is not None else build_secret_store(config),
        prompt_registry=prompt_registry,
        manifest_lookup=lambda agent_id, version: manifest_registry_lookup(kp().manifests)(agent_id, version),
        task_resolver=DbTaskResolver(factory), purposes=PURPOSES)


# ------------------------------------------------------------------------------------------ call-site helpers
def gateway_http_error(d: GatewayDenied, gateway: AIGateway, purpose: str | None = None) -> tuple[int, dict[str, Any]]:
    """HTTP status + body for a controlled refusal. No provider registered at all => the legacy `external_ai_disabled`."""
    code = d.code
    base = {"gateway_code": code, "request_id": d.request_id}
    if code in ("no_authorized_provider", "provider_not_configured") and not gateway.describe_providers():
        return 503, {"code": "external_ai_disabled", "message":
                     "External AI model execution is disabled; no AI provider is configured", **base}
    if purpose in LOCAL_ONLY_PURPOSES and code in ("no_authorized_provider", "provider_not_configured") and not any(
            dd.location == "local" for ds in gateway.describe_providers().values() for dd in ds):
        return 503, {"code": "local_inference_unavailable", "message":
                     "This purpose runs only on a local model and no local model is configured", **base}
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
