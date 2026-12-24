"""REST /api/v1 administration of the AI Gateway (Phase 2; see docs/01-architecture/ai-architecture/AI_GATEWAY_INTEGRATION.md).

  GET /api/v1/organizations/{org}/ai-policy     security.read    the organization's AI policy (default = deny external)
  PUT /api/v1/organizations/{org}/ai-policy     security.manage  validated, optimistic-locked, chained audit `ai.policy.updated`
  GET /api/v1/organizations/{org}/ai-usage      security.read    totals by period/provider/model/purpose + recent records
  GET /api/v1/organizations/{org}/ai-providers  security.read    registered provider/model descriptors + health

Everything is scoped to the caller's organization by RLS and by the tenant dependency (non-members get 404). No endpoint
returns prompt text, response text or secrets: usage rows are metadata only and provider descriptors carry no keys.
"""
from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from typing import Any, Callable, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from aurora.ai_gateway.ports import BUDGET_KEYS, TenantAIPolicy
from aurora.retrieval import Classification

from app.ai_gateway_service import (
    LOCAL_ONLY_PURPOSES, PURPOSES, build_gateway, get_health_registry, policy_from_dict, policy_to_dict)
from app.ai_governance_api import provider_states
from app.config import settings
from app.enterprise_core import TenantContext, append_audit_event, build_tenant_dependencies
from app.models import AIBudgetCounter, AIModelApproval, AITenantPolicy, AIUsageRecord
from app.problem import ProblemError

DEFAULT_POLICY = TenantAIPolicy()


class AIPolicyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0, le=2**31 - 1, description="current version (0 when no policy exists yet)")
    external_enabled: bool
    # RESTRICTED is never externally allowed: it is not an accepted value.
    max_external_classification: Literal["PUBLIC", "INTERNAL", "CONFIDENTIAL"]
    allowed_providers: list[str] = Field(default_factory=list, max_length=10)
    allowed_purposes: list[str] = Field(default_factory=list, max_length=20)
    redact_pii_external: bool = True
    block_on_injection: bool = True
    budgets: dict[str, float | None] = Field(default_factory=dict)

    @field_validator("budgets")
    @classmethod
    def _budgets(cls, v: dict[str, float | None]) -> dict[str, float | None]:
        unknown = set(v) - set(BUDGET_KEYS)
        if unknown:
            raise ValueError(f"unknown budget keys: {sorted(unknown)}")
        for k, x in v.items():
            if x is not None and (not math.isfinite(x) or x < 0):
                raise ValueError(f"budget {k} must be a finite number >= 0")
        return v


def _policy_view(p: TenantAIPolicy) -> dict[str, Any]:
    return policy_to_dict(p)


def _period_expr(db):
    return func.to_char(AIUsageRecord.created_at, "YYYY-MM") if db.get_bind().dialect.name == "postgresql" \
        else func.strftime("%Y-%m", AIUsageRecord.created_at)


def create_ai_router(current_user: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/v1/organizations/{organization_id}", tags=["ai-gateway-v1"])
    _tenant, require_permission = build_tenant_dependencies(current_user)

    @router.get("/ai-policy")
    def get_policy(ctx: TenantContext = Depends(require_permission("security.read"))):
        org = ctx.organization_id
        row = ctx.db.execute(select(AITenantPolicy).where(AITenantPolicy.organization_id == org)).scalar_one_or_none()
        gw = build_gateway(ctx.db)
        policy = DEFAULT_POLICY if row is None else policy_from_dict(json.loads(row.policy_json))
        return {"organization_id": org, "configured": row is not None, "version": row.version if row else 0,
                "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
                "policy": _policy_view(policy), "available_providers": sorted(gw.describe_providers()),
                "available_purposes": sorted(PURPOSES),
                "note": "Without a policy (or with external_enabled=false) no request is sent to an external provider."}

    @router.put("/ai-policy")
    def put_policy(body: AIPolicyIn, ctx: TenantContext = Depends(require_permission("security.manage"))):
        org = ctx.organization_id
        gw = build_gateway(ctx.db)
        known = set(gw.describe_providers())
        bad = [p for p in body.allowed_providers if p not in known]
        if bad:
            raise ProblemError(422, "unknown_provider", "allowed_providers contains provider ids that are not registered")
        badp = [p for p in body.allowed_purposes if p not in PURPOSES]
        if badp:
            raise ProblemError(422, "unknown_purpose", "allowed_purposes contains unregistered purposes")
        policy = TenantAIPolicy(
            external_enabled=body.external_enabled,
            max_external_classification=Classification[body.max_external_classification],
            allowed_providers=tuple(dict.fromkeys(body.allowed_providers)),
            allowed_purposes=tuple(p for p in dict.fromkeys(body.allowed_purposes) if p not in LOCAL_ONLY_PURPOSES),
            redact_pii_external=body.redact_pii_external, block_on_injection=body.block_on_injection,
            budgets={k: body.budgets.get(k) for k in BUDGET_KEYS})
        new = policy_to_dict(policy)
        row = ctx.db.execute(select(AITenantPolicy).where(AITenantPolicy.organization_id == org)).scalar_one_or_none()
        current_version = row.version if row is not None else 0
        if body.expected_version != current_version:
            raise ProblemError(409, "ai_policy_version_conflict", "The policy was changed by someone else; reload it")
        old = policy_to_dict(policy_from_dict(json.loads(row.policy_json))) if row is not None else policy_to_dict(DEFAULT_POLICY)
        now = datetime.now(timezone.utc)
        try:
            if row is None:
                ctx.db.add(AITenantPolicy(organization_id=org, policy_json=json.dumps(new, sort_keys=True), version=1,
                                          updated_by=ctx.user.id, updated_at=now))
                ctx.db.flush()
            else:
                res = ctx.db.execute(update(AITenantPolicy).where(
                    AITenantPolicy.organization_id == org, AITenantPolicy.version == current_version).values(
                    policy_json=json.dumps(new, sort_keys=True), version=current_version + 1,
                    updated_by=ctx.user.id, updated_at=now))
                if res.rowcount != 1:
                    raise ProblemError(409, "ai_policy_version_conflict", "The policy was changed by someone else; reload it")
        except IntegrityError:
            ctx.db.rollback()
            raise ProblemError(409, "ai_policy_version_conflict", "The policy was changed by someone else; reload it") from None
        changes = {k: {"from": old[k], "to": new[k]} for k in new if old.get(k) != new[k]}
        append_audit_event(ctx.db, org, ctx.user.id, "ai.policy.updated", "ai_policy", str(org),
                           {"version_from": current_version, "version_to": current_version + 1, "changes": changes})
        ctx.db.commit()
        return {"organization_id": org, "configured": True, "version": current_version + 1, "policy": new,
                "changed_fields": sorted(changes)}

    @router.get("/ai-usage")
    def get_usage(limit: int = Query(50, ge=1, le=200), period: str | None = Query(None, pattern=r"^\d{4}-\d{2}$"),
                  ctx: TenantContext = Depends(require_permission("security.read"))):
        org, db = ctx.organization_id, ctx.db
        per = _period_expr(db)
        q = select(per.label("period"), AIUsageRecord.provider, AIUsageRecord.model, AIUsageRecord.purpose,
                   AIUsageRecord.outcome, func.count().label("n"), func.coalesce(func.sum(AIUsageRecord.input_tokens), 0),
                   func.coalesce(func.sum(AIUsageRecord.output_tokens), 0),
                   func.coalesce(func.sum(AIUsageRecord.cost_estimated), 0.0)
                   ).where(AIUsageRecord.organization_id == org)
        if period:
            q = q.where(per == period)
        q = q.group_by(per, AIUsageRecord.provider, AIUsageRecord.model, AIUsageRecord.purpose, AIUsageRecord.outcome
                       ).order_by(per.desc()).limit(1000)
        groups: dict[tuple, dict[str, Any]] = {}
        for pe, prov, model, purpose, outcome, n, tin, tout, cost in db.execute(q):
            g = groups.setdefault((pe, prov, model, purpose), {
                "period": pe, "provider": prov, "model": model, "purpose": purpose, "requests": 0, "succeeded": 0,
                "denied": 0, "failed": 0, "input_tokens": 0, "output_tokens": 0, "cost_estimated": 0.0})
            g["requests"] += n
            key = "succeeded" if outcome == "success" else outcome
            if key in g:
                g[key] += n
            g["input_tokens"] += int(tin or 0)
            g["output_tokens"] += int(tout or 0)
            g["cost_estimated"] += float(cost or 0.0)
        rq = select(AIUsageRecord).where(AIUsageRecord.organization_id == org)
        if period:
            rq = rq.where(per == period)
        recent = db.execute(rq.order_by(AIUsageRecord.created_at.desc()).limit(limit)).scalars().all()
        counters = db.execute(select(AIBudgetCounter).where(AIBudgetCounter.organization_id == org)
                              .order_by(AIBudgetCounter.scope, AIBudgetCounter.period).limit(200)).scalars().all()
        return {
            "organization_id": org, "totals": list(groups.values()),
            "recent": [{"request_id": r.request_id, "created_at": r.created_at.isoformat() if r.created_at else None,
                        "task_id": r.task_id, "execution_id": r.execution_id, "agent_id": r.agent_id,
                        "principal": r.principal, "purpose": r.purpose, "provider": r.provider, "model": r.model,
                        "location": r.location, "classification_declared": r.classification_declared,
                        "classification_effective": r.classification_effective, "decision": r.decision,
                        "outcome": r.outcome, "error_category": r.error_category, "input_tokens": r.input_tokens,
                        "output_tokens": r.output_tokens, "total_tokens": r.total_tokens,
                        "usage_source": r.usage_source, "cost_estimated": r.cost_estimated,
                        "cost_reported": r.cost_reported, "currency": r.currency, "latency_ms": r.latency_ms,
                        "attempts": r.attempts, "trace_id": r.trace_id} for r in recent],
            "budget_counters": [{"scope": c.scope, "scope_key": c.scope_key, "period": c.period,
                                 "reserved_tokens": c.reserved_tokens, "used_tokens": c.used_tokens,
                                 "reserved_cost": c.reserved_cost, "used_cost": c.used_cost} for c in counters],
            "content_included": False}

    @router.get("/ai-providers")
    def get_providers(ctx: TenantContext = Depends(require_permission("security.read"))):
        gw = build_gateway(ctx.db)
        health = gw.health()
        registry = get_health_registry()
        approvals = {(a.provider_id, a.model_id): a for a in ctx.db.execute(select(AIModelApproval).where(
            AIModelApproval.organization_id == ctx.organization_id)).scalars()}

        def _approval(pid: str, mid: str) -> dict[str, Any]:
            a = approvals.get((pid, mid))
            return {"status": a.status if a else "not_approved", "decided_by": a.decided_by if a else None,
                    "decided_at": a.decided_at.isoformat() if a and a.decided_at else None}

        def _health(pid: str, h, st: dict[str, Any]) -> dict[str, Any]:
            g = registry.state(pid)
            retry = None if g.retry_at is None else datetime.fromtimestamp(
                time.time() + max(0.0, g.retry_at - time.monotonic()), timezone.utc).isoformat()
            # the health state shows a platform-level disable (durable, any worker) as DISABLED; a TENANT disable is reported
            # separately (`tenant`) and never changes the global state other tenants see
            state = "DISABLED" if st["global_state"] == "disabled" else g.state.value
            return {"available": bool(h.available) if h else False, "detail": (g.detail or (h.detail if h else ""))[:200],
                    "state": state, "consecutive_failures": g.consecutive_failures, "retry_at": retry}
        items = []
        for pid, descs in gw.describe_providers().items():
            h = health.get(pid)
            st = provider_states(ctx.db, ctx.organization_id, pid)
            items.append({
                "provider_id": pid, "health": _health(pid, h, st),
                "global": {"state": st["global_state"]}, "tenant": {"state": st["tenant_state"]},
                "effective_state": st["effective_state"],
                "models": [{"model_id": d.model_id, "approval": _approval(pid, d.model_id), "model_version": d.model_version, "location": d.location,
                            "capabilities": sorted(d.capabilities), "context_window": d.context_window,
                            "max_output_tokens": d.max_output_tokens, "quality_tier": d.quality_tier,
                            "data_handling": dict(d.data_handling),
                            "pricing": {"currency": d.pricing.currency, "input_per_mtok": d.pricing.input_per_mtok,
                                        "output_per_mtok": d.pricing.output_per_mtok,
                                        "cached_input_per_mtok": d.pricing.cached_input_per_mtok}} for d in descs]})
        return {"organization_id": ctx.organization_id, "providers": items,
                "external_egress_enabled": bool(settings.aurora_ai_external_egress_enabled),
                "note": "Providers are registered only when explicitly configured; no secrets are exposed here."}

    return router
