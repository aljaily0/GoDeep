"""REST /api/v1 AI governance (contract: docs/01-architecture/ai-architecture/AI_GOVERNANCE_API.md).

  POST /ai-models/approve | /ai-models/disable        security.manage   per-tenant model activation (no row = not approved)
  POST /ai-providers/{pid}/disable | /enable          security.manage   TENANT-scope provider switch (this organization only)
  GET|POST /api/v1/platform/ai-providers[/{pid}/disable|enable]
                                                      Platform Operator GLOBAL provider switch (AURORA_PLATFORM_OPERATOR_USER_IDS; fail closed)
  GET  /ai-egress-policy                              security.read
  PUT  /ai-egress-policy                              security.manage   validated, version increments, audited
  GET  /ai-egress-audit                               security.read     cursor paged, newest first
  POST /knowledge/public-query[/prepare]              tasks.update      step 1: normalize + firewall + route, NOTHING is transmitted;
                                                                        returns the exact outbound query, destination and a single-use confirmation id
  POST /knowledge/public-query/confirm                tasks.update      step 2: explicit per-query confirmation bound to query + destination
  POST /knowledge/retrieve                            tasks.update      allowlisted public documentation retrieval

Every decision is made server-side by the kernel (Egress Firewall, Response Firewall, retrieval policy, gateway); this module
only validates, wires and records. No response carries a secret, a key or a secret path, and nothing ever echoes the private
text of a request. Model/response content is returned as UNTRUSTED data.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, NoReturn
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from aurora.ai_gateway.contracts import GatewayDenied, Principal
from aurora.ai_gateway.egress import (CATEGORIES, QueryNormalizer, OutboundPublicQuery, build_public_request)
from aurora.public_retrieval import PublicKnowledgeRetriever, RetrievalDenied, RetrievalPolicy, SourceEntry
from aurora.retrieval import Classification

from app.ai_gateway_service import (
    _KernelKillSwitch, build_gateway, gateway_http_error, get_health_registry, pinned_destination, session_factory_for)
from app.api_contracts import decode_int_cursor_compat, encode_cursor
from app.config import settings
from app.db import get_db
from app.enterprise_core import TenantContext, append_audit_event, build_tenant_dependencies
from app.models import (AIEgressAudit, AIEgressPolicy, AIModelApproval, AIPlatformProviderEvent, AIProviderGlobalControl,
                        AIProviderTenantControl, AIPublicQueryConfirmation)
from app.problem import ProblemError, get_correlation_id

log = logging.getLogger("ai_business_os.ai_governance")
CONFIRMATION_TTL_SECONDS = 120          # a confirmation is short-lived, single-use and bound to ONE query + ONE destination
_UUID = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"

RATE_LIMIT = 20
RATE_WINDOW = 60.0
_rate_lock = threading.Lock()
_rate: dict[tuple[int, int], deque] = defaultdict(deque)
_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9.\-]{0,251}[a-z0-9])?$")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\-/]{0,119}")          # model ids: strict ASCII, matched with fullmatch
_PID = re.compile(r"[a-z][a-z0-9_\-]{0,59}")                       # provider ids: strict ASCII, never normalised into each other


def reset_rate_limits() -> None:
    with _rate_lock:
        _rate.clear()


def _rate_limited(org: int, user: int) -> bool:
    now = time.monotonic()
    with _rate_lock:
        q = _rate[(org, user)]
        while q and now - q[0] > RATE_WINDOW:
            q.popleft()
        if len(q) >= RATE_LIMIT:
            return True
        q.append(now)
        return False


def make_retriever(policy: RetrievalPolicy) -> PublicKnowledgeRetriever:
    """Seam for tests (they inject a fake resolver/transport); production uses the DNS-pinned safe fetcher."""
    return PublicKnowledgeRetriever(policy)


# ------------------------------------------------------------------------------------------------------- schemas
class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModelDecisionIn(_Strict):
    provider_id: str = Field(min_length=1, max_length=60, pattern=r"^[a-z][a-z0-9_\-]*$")
    model_id: str = Field(min_length=1, max_length=120)
    note: str = Field(default="", max_length=500)

    @field_validator("model_id")
    @classmethod
    def _mid(cls, v: str) -> str:
        if not _ID.fullmatch(v):
            raise ValueError("invalid model_id")
        return v


class ProviderSwitchIn(_Strict):
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("reason")
    @classmethod
    def _reason(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 3:
            raise ValueError("reason is required")
        return v


class ConfirmIn(_Strict):
    confirmation_id: str = Field(pattern=_UUID)
    query: str = Field(min_length=1, max_length=2000)
    provider: str = Field(min_length=1, max_length=60)
    model: str = Field(min_length=1, max_length=120)

    @field_validator("provider")
    @classmethod
    def _prov(cls, v: str) -> str:
        if not _PID.fullmatch(v):
            raise ValueError("invalid provider")
        return v

    @field_validator("model")
    @classmethod
    def _mod(cls, v: str) -> str:
        if not _ID.fullmatch(v):
            raise ValueError("invalid model")
        return v


class SourceIn(_Strict):
    kind: str
    host: str = Field(max_length=253)
    path_prefixes: list[str] = Field(default_factory=list, max_length=20)
    ports: list[int] = Field(default_factory=list, max_length=10)
    license_hint: str | None = Field(default=None, max_length=60)


class EgressPolicyIn(_Strict):
    expected_version: int | None = Field(default=None, ge=0, le=2**31 - 1)
    enabled: bool = False
    allowed_categories: list[str] = Field(default_factory=list, max_length=len(CATEGORIES))
    max_query_chars: int = Field(default=200, ge=20, le=400)
    allowed_providers: list[str] = Field(default_factory=list, max_length=10)
    allowed_url_hosts: list[str] = Field(default_factory=list, max_length=50)
    private_terms: list[str] = Field(default_factory=list, max_length=200)
    retrieval_enabled: bool = False
    retrieval_sources: list[SourceIn] = Field(default_factory=list, max_length=50)

    @field_validator("allowed_categories")
    @classmethod
    def _cats(cls, v: list[str]) -> list[str]:
        bad = [c for c in v if c not in CATEGORIES]
        if bad:
            raise ValueError("unknown egress category")
        return list(dict.fromkeys(v))

    @field_validator("allowed_url_hosts")
    @classmethod
    def _hosts(cls, v: list[str]) -> list[str]:
        for h in v:
            if h != h.lower() or "://" in h or "/" in h or not _HOST.fullmatch(h):
                raise ValueError("allowed_url_hosts must be lowercase host names without scheme or path")
        return list(dict.fromkeys(v))

    @field_validator("private_terms")
    @classmethod
    def _terms(cls, v: list[str]) -> list[str]:
        out = []
        for t in v:
            t = t.strip()
            if not t or len(t) > 120:
                raise ValueError("private_terms entries must be 1-120 characters")
            out.append(t)
        return list(dict.fromkeys(out))


class PublicQueryIn(_Strict):
    category: str | None = None
    query: str | None = Field(default=None, max_length=2000)
    private_request: str | None = Field(default=None, max_length=32000)

    @model_validator(mode="after")
    def _one_form(self) -> "PublicQueryIn":
        generic = self.category is not None or self.query is not None
        if (self.private_request is not None) == generic:
            raise ValueError("send either {category, query} or {private_request}")
        if generic and (self.category not in CATEGORIES or not (self.query or "").strip()):
            raise ValueError("category must be a known category and query must not be empty")
        if self.private_request is not None and not self.private_request.strip():
            raise ValueError("private_request must not be empty")
        return self


class RetrieveIn(_Strict):
    url: str = Field(min_length=8, max_length=2000)
    purpose: str = Field(default="documentation", pattern=r"^(documentation|code_reference)$")


# ------------------------------------------------------------------------------------------------------- helpers
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _j(raw: Any) -> list:
    try:
        v = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return v if isinstance(v, list) else []


def policy_view(row: AIEgressPolicy | None) -> dict[str, Any]:
    if row is None:
        return {"enabled": False, "allowed_categories": [], "max_query_chars": 200, "allowed_providers": [],
                "allowed_url_hosts": [], "private_terms": [], "retrieval_enabled": False, "retrieval_sources": [],
                "version": 0, "configured": False}
    return {"enabled": bool(row.enabled), "allowed_categories": _j(row.allowed_categories),
            "max_query_chars": row.max_query_chars, "allowed_providers": _j(row.allowed_providers),
            "allowed_url_hosts": _j(row.allowed_url_hosts), "private_terms": _j(row.private_terms),
            "retrieval_enabled": bool(row.retrieval_enabled), "retrieval_sources": _j(row.retrieval_sources),
            "version": row.version, "configured": True}


def _safe_url(url: str) -> str:
    """Stored/audited form of a requested URL: no query string and no fragment (they may carry tokens)."""
    try:
        p = urlsplit(url)
        return f"{p.scheme}://{p.netloc}{p.path}"[:2000]
    except ValueError:
        return ""


def _problem_denied(status: int, code: str, detail: str, reasons: list[str]) -> ProblemError:
    return ProblemError(status, code, detail, extra={"reasons": [str(r)[:120] for r in reasons][:20]})


def _split_reasons(reason: str) -> list[str]:
    return [r for r in (reason or "").split(",") if r][:20]


def platform_operator_ids() -> frozenset[int]:
    """Parsed AURORA_PLATFORM_OPERATOR_USER_IDS. Empty, unparsable or partly invalid => EMPTY set (nobody): fail closed."""
    raw = [x.strip() for x in (getattr(settings, "aurora_platform_operator_user_ids", "") or "").split(",") if x.strip()]
    if not raw or any(not (x.isascii() and x.isdigit()) or int(x) <= 0 for x in raw):   # ASCII digits only: no fullwidth/other-script digits
        return frozenset()
    return frozenset(int(x) for x in raw)


def is_platform_operator(user: Any) -> bool:
    try:
        uid = int(getattr(user, "id", 0) or 0)
        return uid > 0 and bool(getattr(user, "is_active", True)) and uid in platform_operator_ids()
    except Exception:  # noqa: BLE001 - authorization cannot be established => not an operator
        return False


def provider_states(db: Session, org: int | None, pid: str) -> dict[str, Any]:
    """Both independent switches of one provider plus the effective result. Unreadable state => reported as disabled."""
    try:
        g = db.get(AIProviderGlobalControl, pid)
        t = db.get(AIProviderTenantControl, (org, pid)) if org is not None else None
        g_dis = bool(g is not None and g.disabled)          # the durable table decides; a stale per-process DISABLED never does
        t_dis = bool(t is not None and t.disabled)
    except Exception:  # noqa: BLE001
        g_dis = t_dis = True
    return {"global_state": "disabled" if g_dis else "enabled", "tenant_state": "disabled" if t_dis else "enabled",
            "effective_state": "disabled" if (g_dis or t_dis) else "enabled"}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def create_ai_platform_router(current_user: Callable) -> APIRouter:
    """Platform-level (no tenant) provider control. Authorization is decided HERE, on the server, from the configured
    Platform Operator list; a tenant role (owner/admin) grants nothing. Every attempt, allowed or denied, is recorded."""
    router = APIRouter(prefix="/api/v1/platform", tags=["ai-platform-v1"])

    def _providers(db: Session) -> dict[str, Any]:
        return build_gateway(db).describe_providers()

    def _event(db: Session, user: Any, pid: str, outcome: str, role: str, prev: str | None, new: str | None,
               reason: str) -> None:
        db.add(AIPlatformProviderEvent(provider_id=pid[:60], scope="platform", outcome=outcome,
                                       actor_user_id=getattr(user, "id", None), actor_role=role, previous_state=prev,
                                       new_state=new, reason=reason[:500], correlation_id=(get_correlation_id() or "")[:100]))

    def _switch(pid: str, enable: bool, body: ProviderSwitchIn, user: Any, db: Session) -> dict[str, Any]:
        if not _PID.fullmatch(pid):                  # strict ASCII id: nothing else is ever stored, compared or audited
            raise ProblemError(422, "invalid_provider_id", "Provider id must be lowercase ASCII letters, digits, '_' or '-'")
        if not is_platform_operator(user):
            _event(db, user, pid, "denied", "non_operator", None, None, body.reason)
            db.commit()
            log.warning("platform provider control denied: user is not a Platform Operator")
            raise ProblemError(403, "platform_operator_required", "Only a Platform Operator can change global provider state")
        if pid not in _providers(db):
            raise ProblemError(404, "provider_not_found", "Provider is not registered")
        row = db.get(AIProviderGlobalControl, pid)
        previous = "disabled" if row is not None and row.disabled else "enabled"
        if row is None:
            row = AIProviderGlobalControl(provider_id=pid)
            db.add(row)
        row.disabled, row.reason, row.updated_by, row.updated_at = (not enable), body.reason, user.id, _now()
        _event(db, user, pid, "applied", "platform_operator", previous, "enabled" if enable else "disabled", body.reason)
        db.commit()
        reg = get_health_registry()
        (reg.enable if enable else reg.disable)(pid)           # this worker applies it at once; every worker reads the table
        return {"provider_id": pid, "scope": "platform", "previous_state": previous,
                "global_state": "enabled" if enable else "disabled", "reason": body.reason}

    @router.get("/ai-providers")
    def platform_providers(user=Depends(current_user), db: Session = Depends(get_db)):
        if not is_platform_operator(user):
            raise ProblemError(403, "platform_operator_required", "Only a Platform Operator can read global provider state")
        rows = {r.provider_id: r for r in db.execute(select(AIProviderGlobalControl)).scalars()}
        return {"providers": [{"provider_id": pid, "global_state": "disabled" if (pid in rows and rows[pid].disabled) else "enabled",
                               "reason": rows[pid].reason if pid in rows else "",
                               "updated_at": rows[pid].updated_at.isoformat() if pid in rows and rows[pid].updated_at else None}
                              for pid in sorted(_providers(db))]}

    @router.post("/ai-providers/{provider_id}/disable")
    def platform_disable(provider_id: str, body: ProviderSwitchIn, user=Depends(current_user), db: Session = Depends(get_db)):
        return _switch(provider_id, False, body, user, db)

    @router.post("/ai-providers/{provider_id}/enable")
    def platform_enable(provider_id: str, body: ProviderSwitchIn, user=Depends(current_user), db: Session = Depends(get_db)):
        return _switch(provider_id, True, body, user, db)

    return router


def create_ai_governance_router(current_user: Callable, kernel_provider: Callable[[], Any] | None = None) -> APIRouter:
    router = APIRouter(prefix="/api/v1/organizations/{organization_id}", tags=["ai-governance-v1"])
    _tenant, require_permission = build_tenant_dependencies(current_user)

    def gateway(ctx: TenantContext):
        return build_gateway(ctx.db, kernel_provider=kernel_provider)

    # ---------------------------------------------------------------------------------------- model approval
    def _decide(ctx: TenantContext, body: ModelDecisionIn, status: str) -> dict[str, Any]:
        org, db = ctx.organization_id, ctx.db
        descs = gateway(ctx).describe_providers().get(body.provider_id) or ()
        desc = next((d for d in descs if d.model_id == body.model_id), None)
        if desc is None:
            raise ProblemError(422, "model_not_configured", "Only a model present in the server configuration can be decided")
        row = db.execute(select(AIModelApproval).where(
            AIModelApproval.organization_id == org, AIModelApproval.provider_id == body.provider_id,
            AIModelApproval.model_id == body.model_id)).scalar_one_or_none()
        now = _now()
        caps = json.dumps(sorted(desc.capabilities))
        if row is None:
            row = AIModelApproval(organization_id=org, provider_id=body.provider_id, model_id=body.model_id)
            db.add(row)
        previous = row.status
        row.status, row.note, row.decided_by, row.decided_at = status, body.note, ctx.user.id, now
        if status == "approved":
            row.capabilities_verified, row.verified_at = caps, now
        db.flush()
        append_audit_event(db, org, ctx.user.id, f"ai.model.{status}", "ai_model", f"{body.provider_id}/{body.model_id}",
                           {"provider_id": body.provider_id, "model_id": body.model_id, "from": previous, "to": status,
                            "location": desc.location})
        db.commit()
        return {"provider_id": body.provider_id, "model_id": body.model_id, "status": status,
                "decided_by": ctx.user.id, "decided_at": now.isoformat(), "note": body.note}

    @router.post("/ai-models/approve")
    def approve_model(body: ModelDecisionIn, ctx: TenantContext = Depends(require_permission("security.manage"))):
        return _decide(ctx, body, "approved")

    @router.post("/ai-models/disable")
    def disable_model(body: ModelDecisionIn, ctx: TenantContext = Depends(require_permission("security.manage"))):
        return _decide(ctx, body, "disabled")

    # ---------------------------------------------------------------------------------- tenant provider switch
    # Tenant scope ONLY: this changes a row of THIS organization. It never touches the platform switch or any other tenant,
    # and enabling here can never lift a platform-level disable (routing requires BOTH switches to be open).
    def _provider_switch(ctx: TenantContext, pid: str, enable: bool, reason: str) -> dict[str, Any]:
        if pid not in gateway(ctx).describe_providers():
            raise ProblemError(404, "provider_not_found", "Provider is not registered")
        org, db = ctx.organization_id, ctx.db
        row = db.get(AIProviderTenantControl, (org, pid))
        previous = "disabled" if row is not None and row.disabled else "enabled"
        new = "enabled" if enable else "disabled"
        now = _now()
        if row is None:
            row = AIProviderTenantControl(organization_id=org, provider_id=pid)
            db.add(row)
        row.disabled, row.reason, row.updated_by, row.updated_at = (not enable), reason, ctx.user.id, now
        db.flush()
        append_audit_event(db, org, ctx.user.id, "ai.provider.enabled" if enable else "ai.provider.disabled",
                           "ai_provider", pid, {"actor_user_id": ctx.user.id, "role": ctx.role, "scope": "tenant",
                                                "organization_id": org, "provider_id": pid, "previous_state": previous,
                                                "new_state": new, "reason": reason, "at": now.isoformat(),
                                                "correlation_id": get_correlation_id()})
        db.commit()
        return {"provider_id": pid, "scope": "tenant", **provider_states(db, org, pid)}

    @router.post("/ai-providers/{provider_id}/disable")
    def disable_provider(provider_id: str, body: ProviderSwitchIn,
                         ctx: TenantContext = Depends(require_permission("security.manage"))):
        return _provider_switch(ctx, provider_id, False, body.reason)

    @router.post("/ai-providers/{provider_id}/enable")
    def enable_provider(provider_id: str, body: ProviderSwitchIn,
                        ctx: TenantContext = Depends(require_permission("security.manage"))):
        return _provider_switch(ctx, provider_id, True, body.reason)

    # --------------------------------------------------------------------------------------------- egress policy
    def _get_row(ctx: TenantContext) -> AIEgressPolicy | None:
        return ctx.db.execute(select(AIEgressPolicy).where(
            AIEgressPolicy.organization_id == ctx.organization_id)).scalar_one_or_none()

    @router.get("/ai-egress-policy")
    def get_egress_policy(ctx: TenantContext = Depends(require_permission("security.read"))):
        v = policy_view(_get_row(ctx))
        return {"organization_id": ctx.organization_id, "policy": v,
                "external_egress_enabled": bool(settings.aurora_ai_external_egress_enabled),
                "effective_enabled": bool(v["enabled"] and settings.aurora_ai_external_egress_enabled),
                "categories": list(CATEGORIES)}

    @router.put("/ai-egress-policy")
    def put_egress_policy(body: EgressPolicyIn, ctx: TenantContext = Depends(require_permission("security.manage"))):
        org, db = ctx.organization_id, ctx.db
        known = set(gateway(ctx).describe_providers())
        if [p for p in body.allowed_providers if p not in known or p == "local"]:
            raise ProblemError(422, "unknown_provider", "allowed_providers must be registered external providers")
        sources = []
        for s in body.retrieval_sources:
            try:
                SourceEntry(kind=s.kind, host=s.host, path_prefixes=tuple(s.path_prefixes), ports=tuple(s.ports),
                            license_hint=s.license_hint)
            except (ValueError, TypeError):
                raise ProblemError(422, "invalid_retrieval_source", "A retrieval source is invalid") from None
            sources.append({"kind": s.kind, "host": s.host, "path_prefixes": list(s.path_prefixes),
                            "ports": list(s.ports), "license_hint": s.license_hint})
        row = _get_row(ctx)
        current = row.version if row is not None else 0
        if body.expected_version is not None and body.expected_version != current:
            raise ProblemError(409, "ai_egress_policy_version_conflict", "The policy was changed by someone else; reload it")
        old = policy_view(row)
        vals = dict(enabled=body.enabled, allowed_categories=json.dumps(body.allowed_categories),
                    max_query_chars=body.max_query_chars, allowed_providers=json.dumps(body.allowed_providers),
                    allowed_url_hosts=json.dumps(body.allowed_url_hosts), private_terms=json.dumps(body.private_terms),
                    retrieval_enabled=body.retrieval_enabled, retrieval_sources=json.dumps(sources, sort_keys=True),
                    version=current + 1, updated_by=ctx.user.id, updated_at=_now())
        if row is None:
            db.add(AIEgressPolicy(organization_id=org, **vals))
        else:
            for k, v in vals.items():
                setattr(row, k, v)
        db.flush()
        new = policy_view(_get_row(ctx))
        changed = sorted(k for k in new if k not in ("version", "configured") and old.get(k) != new[k])
        # private_terms values are not copied into the audit chain: only that they changed (and how many there are)
        append_audit_event(db, org, ctx.user.id, "ai.egress_policy.updated", "ai_egress_policy", str(org),
                           {"version_from": current, "version_to": current + 1, "changed_fields": changed,
                            "enabled": new["enabled"], "retrieval_enabled": new["retrieval_enabled"],
                            "private_terms_count": len(new["private_terms"])})
        db.commit()
        return {"organization_id": org, "policy": new, "changed_fields": changed,
                "external_egress_enabled": bool(settings.aurora_ai_external_egress_enabled)}

    # ---------------------------------------------------------------------------------------------- egress audit
    @router.get("/ai-egress-audit")
    def list_egress_audit(cursor: str | None = Query(None, max_length=300), limit: int = Query(50, ge=1, le=200),
                          kind: str | None = Query(None, pattern=r"^(query|retrieval)$"),
                          decision: str | None = Query(None, pattern=r"^[a-z_]{1,30}$"),
                          ctx: TenantContext = Depends(require_permission("security.read"))):
        q = select(AIEgressAudit).where(AIEgressAudit.organization_id == ctx.organization_id)
        if kind:
            q = q.where(AIEgressAudit.kind == kind)
        if decision:
            q = q.where(AIEgressAudit.decision == decision)
        after = decode_int_cursor_compat(cursor)           # opaque cursor; the legacy raw-integer form is still accepted
        if after:
            q = q.where(AIEgressAudit.id < after)
        rows = list(ctx.db.execute(q.order_by(AIEgressAudit.id.desc()).limit(limit + 1)).scalars())
        page = rows[:limit]
        return {"items": [{
            "id": r.id, "kind": r.kind, "request_id": r.request_id, "decision": r.decision, "category": r.category,
            "normalized_query": r.normalized_query, "query_sha256": r.query_sha256, "query_chars": r.query_chars,
            "reasons": _j(r.reasons), "detections": _j(r.detections), "provider": r.provider, "host": r.host,
            "url": r.url, "final_url": r.final_url, "resolved_ip": r.resolved_ip, "content_sha256": r.content_sha256,
            "license": json.loads(r.license) if r.license else None, "policy_version": r.policy_version,
            "actor_user_id": r.actor_user_id, "created_at": r.created_at.isoformat() if r.created_at else None}
            for r in page], "next_cursor": encode_cursor(page[-1].id) if len(rows) > limit else None}

    # -------------------------------------------------------------------------------------------- public query
    # Two steps, no exceptions: PREPARE never transmits; CONFIRM transmits only the exact query to the exact destination the
    # user was shown, through the gateway (so the Egress Firewall inspects the real outbound call again and may still deny).
    def _raise_gateway(d: GatewayDenied, gw: Any) -> NoReturn:
        if d.code == "egress_denied":
            raise _problem_denied(403, "egress_denied", "The request was refused by the egress firewall",
                                  _split_reasons(d.reason)) from None
        if d.code in ("no_authorized_provider", "provider_not_configured"):
            if not any(dd.location == "external" for ds in gw.describe_providers().values() for dd in ds):
                raise ProblemError(503, "external_egress_disabled", "No external provider is registered") from None
            raise _problem_denied(403, "egress_denied", "No provider is authorised for this public query",
                                  [d.code]) from None
        status, detail = gateway_http_error(d, gw, "public_knowledge")
        raise ProblemError(status, detail["code"], detail["message"],
                           extra={"gateway_code": d.code, "request_id": d.request_id}) from None

    def _outbound_query(gw: Any, principal: Principal, tenant: str, body: PublicQueryIn, trace: str) -> OutboundPublicQuery:
        if body.private_request is not None:
            norm = QueryNormalizer(gw, gw._egress).normalize(principal, tenant, body.private_request, trace_id=trace)
            if not norm.allowed:
                detail = norm.detail or ""
                tail = detail.split(":", 1)[-1]
                if tail in ("kill_switch_active", "kill_switch_unavailable"):
                    raise ProblemError(503, tail, "AI model access is stopped by the emergency stop")
                if tail in ("no_authorized_provider", "provider_not_configured"):
                    raise ProblemError(503, "local_inference_unavailable",
                                       "Normalizing a private request needs an approved local model")
                if detail.startswith("normalization_unavailable") and tail in (
                        "malformed_model_output", "provider_error", "response_too_large", "internal_error", "error"):
                    raise ProblemError(502, "normalization_failed", "The local model could not normalize the request")
                raise _problem_denied(403, "egress_denied", "The request was refused by the egress firewall",
                                      list(norm.decision.reasons) + list(norm.decision.detections))
            return norm.query
        try:
            return OutboundPublicQuery(body.category, body.query)
        except ValueError:
            raise ProblemError(422, "invalid_public_query", "The public query is empty or too long") from None

    def _conf_audit(ctx: TenantContext, decision: str, *, cid: str, sha: str | None, chars: int | None,
                    category: str | None, provider: str | None, host: str | None, reasons: list[str],
                    detections: list[str] | None = None, query: str | None = None) -> None:
        """Egress-audit row for a confirmation step. The query text is stored only when it is the firewall-approved public
        query (same rule as an allowed query); rejections carry hashes/lengths only."""
        ctx.db.add(AIEgressAudit(
            organization_id=ctx.organization_id, kind="query", request_id=cid, decision=decision, category=category,
            normalized_query=query, query_sha256=sha, query_chars=chars, reasons=json.dumps(reasons[:20]),
            detections=json.dumps(list(detections or [])[:20]), provider=provider, host=host, actor_user_id=ctx.user.id))

    @router.post("/knowledge/public-query")
    @router.post("/knowledge/public-query/prepare")
    def public_query_prepare(body: PublicQueryIn, ctx: TenantContext = Depends(require_permission("tasks.update"))):
        org = ctx.organization_id
        if _rate_limited(org, ctx.user.id):
            raise ProblemError(429, "rate_limited", "Too many public knowledge requests; retry in a minute")
        if not settings.aurora_ai_external_egress_enabled:
            raise ProblemError(503, "external_egress_disabled", "External egress is disabled on this platform")
        gw = gateway(ctx)
        tenant = str(org)
        principal = Principal("user", str(ctx.user.id), tenant)
        trace = get_correlation_id()
        try:
            query = _outbound_query(gw, principal, tenant, body, trace)
            req = build_public_request(principal, tenant, query, trace_id=trace)
            provider, model, location = gw.plan_destination(req)          # dry run: nothing reserved, recorded or sent
            host = getattr(gw._providers.get(provider), "host", None)
            host = host if isinstance(host, str) else None
            if location == "external":
                dec = gw._egress.evaluate(query.query, category=query.category, declared_classification=Classification.PUBLIC,
                                          provider_id=provider, tenant_id=tenant)
                if not dec.allowed:
                    _conf_audit(ctx, "denied", cid=str(uuid.uuid4()), sha=dec.query_sha256,
                                chars=dec.query_chars, category=dec.category, provider=provider, host=host,
                                reasons=list(dec.reasons), detections=list(dec.detections))
                    ctx.db.commit()
                    raise _problem_denied(403, "egress_denied", "The request was refused by the egress firewall",
                                          list(dec.reasons) + list(dec.detections))
        except GatewayDenied as d:
            _raise_gateway(d, gw)
        cid = str(uuid.uuid4())
        now = _now()
        expires = now + timedelta(seconds=CONFIRMATION_TTL_SECONDS)
        sha = _sha(query.query)
        ctx.db.add(AIPublicQueryConfirmation(
            id=cid, organization_id=org, user_id=ctx.user.id, query_sha256=sha, normalized_query=query.query,
            category=query.category, provider_id=provider, model_id=model, created_at=now, expires_at=expires))
        _conf_audit(ctx, "confirmation_created", cid=cid, sha=sha, chars=len(query.query), category=query.category,
                    provider=provider, host=host, reasons=["awaiting_user_confirmation"], query=query.query)
        append_audit_event(ctx.db, org, ctx.user.id, "ai.public_query.confirmation_created", "ai_public_query", cid,
                           {"confirmation_id": cid, "provider": provider, "model": model, "location": location,
                            "query_sha256": sha, "query_chars": len(query.query), "category": query.category,
                            "expires_at": expires.isoformat(), "transmitted": False})
        ctx.db.commit()
        external = location == "external"
        return {"decision": "confirmation_required", "transmitted": False, "confirmation_id": cid,
                "expires_at": expires.isoformat(), "ttl_seconds": CONFIRMATION_TTL_SECONDS,
                "outbound_query": query.query, "normalized_query": query.query, "category": query.category,
                "destination": {"provider": provider, "model": model, "location": location, "host": host},
                "leaves_local_environment": external,
                "notice": ("This exact query will leave the local AURORA environment and be sent to the external provider shown. "
                           "Nothing else (no repository content, code, customer data or context) is sent. Confirm to send it "
                           "once; any change to the query or destination cancels this confirmation.") if external else
                          ("This query is answered by a local model and does not leave the local AURORA environment.")}

    @router.post("/knowledge/public-query/confirm")
    def public_query_confirm(body: ConfirmIn, ctx: TenantContext = Depends(require_permission("tasks.update"))):
        org, db = ctx.organization_id, ctx.db
        if _rate_limited(org, -ctx.user.id):       # own bucket: confirm is bound to a prepared query
            raise ProblemError(429, "rate_limited", "Too many public knowledge requests; retry in a minute")
        if not settings.aurora_ai_external_egress_enabled:
            raise ProblemError(503, "external_egress_disabled", "External egress is disabled on this platform")
        cid = body.confirmation_id.lower()
        sub_sha = _sha(body.query)

        def reject(reasons: list[str], row: AIPublicQueryConfirmation | None, burn: bool) -> NoReturn:
            if row is not None and burn and row.used_at is None:
                db.execute(update(AIPublicQueryConfirmation).where(
                    AIPublicQueryConfirmation.id == cid, AIPublicQueryConfirmation.organization_id == org,
                    AIPublicQueryConfirmation.used_at.is_(None)).values(used_at=_now(), outcome=f"invalidated:{reasons[0]}"[:60]).execution_options(synchronize_session=False))
            _conf_audit(ctx, "confirmation_rejected", cid=cid, sha=sub_sha, chars=len(body.query), category=None,
                        provider=body.provider[:60], host=None, reasons=reasons)
            append_audit_event(db, org, ctx.user.id, "ai.public_query.confirmation_rejected", "ai_public_query", cid,
                               {"confirmation_id": cid, "reasons": reasons, "query_sha256": sub_sha,
                                "provider": body.provider[:60], "model": body.model[:120], "transmitted": False})
            db.commit()
            raise _problem_denied(403, "confirmation_invalid", "The confirmation is not valid for this query and destination",
                                  reasons)

        row = db.execute(select(AIPublicQueryConfirmation).where(
            AIPublicQueryConfirmation.id == cid, AIPublicQueryConfirmation.organization_id == org)).scalar_one_or_none()
        if row is None:
            reject(["confirmation_not_found"], None, False)
        if row.user_id != ctx.user.id:
            reject(["confirmation_not_found"], row, False)           # another user's confirmation is never consumed or burned
        expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)
        if row.used_at is not None:
            reject(["confirmation_already_used"], row, False)
        if expires <= _now():
            reject(["confirmation_expired"], row, True)
        if not hmac.compare_digest(sub_sha, row.query_sha256) or body.query != row.normalized_query:
            reject(["query_changed"], row, True)
        if body.provider != row.provider_id or body.model != row.model_id:
            reject(["destination_changed"], row, True)
        # atomic single use: exactly one concurrent confirm can flip used_at
        won = db.execute(update(AIPublicQueryConfirmation).where(
            AIPublicQueryConfirmation.id == cid, AIPublicQueryConfirmation.organization_id == org,
            AIPublicQueryConfirmation.user_id == ctx.user.id, AIPublicQueryConfirmation.used_at.is_(None),
            AIPublicQueryConfirmation.expires_at > _now()).values(used_at=_now(), outcome="confirmed").execution_options(synchronize_session=False)).rowcount
        if won != 1:
            db.rollback()
            reject(["confirmation_already_used"], None, False)
        _conf_audit(ctx, "confirmation_confirmed", cid=cid, sha=row.query_sha256, chars=len(row.normalized_query),
                    category=row.category, provider=row.provider_id, host=None, reasons=["user_confirmed"])
        append_audit_event(db, org, ctx.user.id, "ai.public_query.confirmed", "ai_public_query", cid,
                           {"confirmation_id": cid, "provider": row.provider_id, "model": row.model_id,
                            "query_sha256": row.query_sha256, "query_chars": len(row.normalized_query)})
        db.commit()
        gw = gateway(ctx)
        tenant = str(org)
        principal = Principal("user", str(ctx.user.id), tenant)

        def outcome(value: str, event: str) -> None:
            db.execute(update(AIPublicQueryConfirmation).where(
                AIPublicQueryConfirmation.id == cid, AIPublicQueryConfirmation.organization_id == org).values(outcome=value[:60]).execution_options(synchronize_session=False))
            append_audit_event(db, org, ctx.user.id, event, "ai_public_query", cid,
                               {"confirmation_id": cid, "provider": row.provider_id, "model": row.model_id,
                                "outcome": value[:60], "query_sha256": row.query_sha256})
            db.commit()

        try:
            query = OutboundPublicQuery(row.category, row.normalized_query)
            req = build_public_request(principal, tenant, query, trace_id=get_correlation_id())
            with pinned_destination(row.provider_id, row.model_id):     # no re-routing, no fallback to another destination
                result = gw.infer(req)
        except GatewayDenied as d:
            outcome(f"denied:{d.code}", "ai.public_query.transmission_denied")
            _raise_gateway(d, gw)
        except ValueError:
            outcome("denied:invalid_query", "ai.public_query.transmission_denied")
            raise ProblemError(422, "invalid_public_query", "The public query is empty or too long") from None
        outcome("transmitted", "ai.public_query.transmitted")
        prov = result.provenance or {}
        ext = prov.get("external_response") or {}
        return {"decision": "allowed", "normalized_query": query.query, "category": query.category,
                "answer": result.text, "untrusted": True,
                "findings": list(ext.get("findings") or []),
                "response": {"urls": ext.get("urls") or [], "code_blocks": ext.get("code_blocks", 0),
                             "commands": ext.get("commands", 0), "executable": False},
                "provider": prov.get("provider"), "model": prov.get("model"), "request_id": result.request_id}

    # ----------------------------------------------------------------------------------------------- retrieval
    def _audit_retrieval(ctx: TenantContext, url: str, decision: str, reasons: list[str], doc: Any = None) -> None:
        host = (urlsplit(url).hostname or "")[:255] if url else ""
        prov = doc.provenance() if doc is not None else {}
        ctx.db.add(AIEgressAudit(
            organization_id=ctx.organization_id, kind="retrieval", decision=decision,
            reasons=json.dumps(reasons[:20]), detections=json.dumps(list(prov.get("injection_findings") or [])[:20]),
            host=host or None, url=_safe_url(url), final_url=_safe_url(prov["final_url"]) if prov else None,
            resolved_ip=prov.get("resolved_ip"), content_sha256=prov.get("sha256"),
            license=json.dumps(prov["license"]) if prov else None, actor_user_id=ctx.user.id))
        ctx.db.commit()

    @router.post("/knowledge/retrieve")
    def retrieve(body: RetrieveIn, ctx: TenantContext = Depends(require_permission("tasks.update"))):
        org = ctx.organization_id
        if _rate_limited(org, ctx.user.id):
            raise ProblemError(429, "rate_limited", "Too many retrieval requests; retry in a minute")
        ks = _KernelKillSwitch(session_factory_for(ctx.db), kernel_provider or _default_kernel())
        try:
            stopped = bool(ks.is_global()) or bool(ks.is_tenant(str(org)))
        except Exception:  # noqa: BLE001 - unreadable emergency-stop state => stopped (fail closed)
            stopped = True
        if stopped:
            raise ProblemError(503, "kill_switch_active", "Retrieval is stopped by the emergency stop")
        row = _get_row(ctx)
        enabled = bool(row is not None and row.retrieval_enabled and settings.aurora_ai_external_egress_enabled)
        try:
            policy = RetrievalPolicy(enabled=enabled, sources=tuple(
                SourceEntry(kind=s["kind"], host=s["host"], path_prefixes=tuple(s.get("path_prefixes") or ()),
                            ports=tuple(s.get("ports") or ()), license_hint=s.get("license_hint"))
                for s in (_j(row.retrieval_sources) if row is not None else [])))
        except (ValueError, TypeError, KeyError):
            policy = RetrievalPolicy(enabled=False)
        parts = urlsplit(body.url)
        if parts.query or parts.fragment or "?" in body.url or "#" in body.url:
            # A caller-supplied query string or fragment is an egress channel the firewall does not inspect:
            # refuse it (server-issued redirects may still carry one; they are re-validated hop by hop).
            _audit_retrieval(ctx, body.url, "denied", ["query_not_allowed"])
            raise ProblemError(403, "retrieval_denied", "The retrieval was refused",
                               extra={"reasons": ["query_not_allowed"]})
        try:
            doc = make_retriever(policy).fetch(body.url, purpose=body.purpose)
        except RetrievalDenied as e:
            _audit_retrieval(ctx, body.url, "denied", [e.code])
            raise ProblemError(403, "retrieval_denied", "The retrieval was refused", extra={"reasons": [e.code]}) from None
        except Exception:  # noqa: BLE001 - never leak internals
            _audit_retrieval(ctx, body.url, "denied", ["fetch_failed"])
            raise ProblemError(403, "retrieval_denied", "The retrieval was refused", extra={"reasons": ["fetch_failed"]}) from None
        _audit_retrieval(ctx, body.url, "allowed", ["retrieved"], doc)
        prov = doc.provenance()
        # Provenance members are also returned flat (UI contract); the authoritative members below override them.
        return {**prov, "decision": "allowed", "provenance": prov, "text": doc.text, "untrusted": True,
                "executable": False, "code_blocks": [b.to_dict() for b in doc.code_blocks],
                "license": doc.license.to_dict()}

    return router


def _default_kernel() -> Callable[[], Any]:
    from app.ai_gateway_service import _default_kernel as dk
    return dk
