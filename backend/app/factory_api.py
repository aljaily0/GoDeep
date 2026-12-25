"""REST /api/v1 Software Product Manufacturing Center (Increment B foundation).

Every route is tenant-scoped through `build_tenant_dependencies` (non-member = 404, RBAC, chained authz audit, RLS session);
foreign rows are 404, never 403. Permissions reuse the existing policy (owner decision D2): `software.read` to view,
`software.write` to change. State changes go through `app.factory_service` only. Nothing here executes code, calls an AI
provider or deploys anything.
"""
from __future__ import annotations

from typing import Callable, Literal

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from aurora.factory import families, lifecycle, stations, trace, workflow
from app import factory_service as svc
from app.api_contracts import validate_idempotency_key
from app.enterprise_core import (
    TenantContext, build_tenant_dependencies, decode_cursor, encode_cursor, idempotency_lookup, idempotency_store,
    request_fingerprint)
from app.models import FactoryEvent, FactoryProduct, FactoryProductVersion, FactoryTraceLink, now_utc
from app.problem import ProblemError

Classification = Literal["public", "internal", "confidential", "restricted"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProductIn(_Strict):
    key: str = Field(min_length=2, max_length=60)
    name: str = Field(min_length=2, max_length=160)
    description: str = Field(default="", max_length=4000)
    family: str = Field(min_length=2, max_length=40)
    workflow_template: str = Field(default="full_product", min_length=2, max_length=40)
    classification: Classification = "internal"
    business_product_id: int | None = None
    legacy_software_project_id: int | None = None
    repository_id: int | None = None

    @field_validator("key", "name", mode="before")
    @classmethod
    def _strip(cls, v):
        return v.strip() if isinstance(v, str) else v


class StatusIn(_Strict):
    status: Literal["active", "on_hold", "retired", "cancelled"]
    reason: str = Field(min_length=3, max_length=1000)


class VersionIn(_Strict):
    version: str = Field(min_length=1, max_length=40)
    notes: str = Field(default="", max_length=4000)


class StartIn(_Strict):
    version_id: int | None = None
    max_attempts: int = Field(default=lifecycle.DEFAULT_MAX_ATTEMPTS, ge=1, le=lifecycle.MAX_ATTEMPTS_CAP)


class ReworkIn(_Strict):
    station_id: str = Field(pattern=r"^S[0-9]{2}$")
    reason: str = Field(min_length=3, max_length=1000)


class JobTransitionIn(_Strict):
    status: Literal["ready", "running", "waiting", "blocked", "failed", "completed", "cancelled"]
    reason: str | None = Field(default=None, max_length=1000)


class TraceLinkIn(_Strict):
    from_type: str = Field(min_length=2, max_length=30)
    from_id: str = Field(min_length=1, max_length=64)
    relation: str = Field(min_length=2, max_length=30)
    to_type: str = Field(min_length=2, max_length=30)
    to_id: str = Field(min_length=1, max_length=64)


def create_factory_router(current_user: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/v1/organizations/{organization_id}/factory", tags=["factory-v1"])
    _tenant, require_permission = build_tenant_dependencies(current_user)
    READ, WRITE = require_permission("software.read"), require_permission("software.write")

    def actor(ctx: TenantContext) -> svc.Actor:
        return svc.Actor(ctx.organization_id, ctx.user.id, "user")

    def idempotent(ctx: TenantContext, scope: str, key: str | None, payload: dict, status: int, apply: Callable[[], dict]):
        """Shared Idempotency-Key contract: a replay returns the stored response; another payload with the key is 422."""
        validate_idempotency_key(key)
        fp = request_fingerprint(payload)
        stored = idempotency_lookup(ctx.db, ctx, scope, key, fp)
        if stored:
            return JSONResponse(stored[1], status_code=stored[0], headers={"Idempotent-Replay": "true"})
        out = apply()
        idempotency_store(ctx.db, ctx, scope, key, fp, status, out)
        try:
            ctx.db.commit()
        except IntegrityError:
            ctx.db.rollback()
            raise ProblemError(409, "idempotency_conflict", "A request with this Idempotency-Key is in progress") from None
        return JSONResponse(out, status_code=status)

    # -- registries (code, identical for every tenant) -----------------------------------------------------------------
    @router.get("/stations")
    def list_stations(ctx: TenantContext = Depends(READ)):
        return {"phases": list(stations.PHASES), "items": [stations.station_json(s) for s in stations.STATIONS]}

    @router.get("/families")
    def list_families(ctx: TenantContext = Depends(READ)):
        return {"levels": list(families.LEVELS), "capabilities": list(families.CAPABILITIES),
                "items": [families.family_json(f) for f in families.FAMILIES]}

    @router.get("/workflow-templates")
    def list_templates(ctx: TenantContext = Depends(READ)):
        return {"gates": [list(g) for g in workflow.GATES], "items": [workflow.template_json(t) for t in workflow.TEMPLATES]}

    @router.get("/trace-schema")
    def trace_schema(ctx: TenantContext = Depends(READ)):
        return {"node_types": list(trace.NODE_TYPES), "available_node_types": list(svc.AVAILABLE_NODE_TYPES),
                "links": [{"from_type": a, "relation": r, "to_type": b} for a, r, b in sorted(trace.ALLOWED)]}

    # -- products ------------------------------------------------------------------------------------------------------
    @router.get("/products")
    def list_products(ctx: TenantContext = Depends(READ), cursor: str | None = Query(default=None),
                      limit: int = Query(default=50, ge=1, le=200)):
        after = decode_cursor(cursor)
        q = select(FactoryProduct).where(FactoryProduct.organization_id == ctx.organization_id)
        if after is not None:
            q = q.where(FactoryProduct.id > after)
        rows = list(ctx.db.execute(q.order_by(FactoryProduct.id).limit(limit + 1)).scalars())
        more = len(rows) > limit
        rows = rows[:limit]
        return {"items": [svc.product_json(r) for r in rows],
                "next_cursor": encode_cursor(rows[-1].id) if more and rows else None}

    @router.post("/products", status_code=201)
    def create_product(body: ProductIn, ctx: TenantContext = Depends(WRITE), idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        def apply():
            return svc.product_json(svc.create_product(
                ctx.db, actor(ctx), key=body.key, name=body.name, description=body.description, family=body.family,
                workflow_template=body.workflow_template, classification=body.classification,
                business_product_id=body.business_product_id,
                legacy_software_project_id=body.legacy_software_project_id, repository_id=body.repository_id))
        return idempotent(ctx, "factory.product.create", idempotency_key, body.model_dump(mode="json"), 201, apply)

    @router.get("/products/{product_id}")
    def get_product(product_id: int, ctx: TenantContext = Depends(READ)):
        p = svc.load_product(ctx.db, ctx.organization_id, product_id)
        jobs = svc.jobs_of(ctx.db, ctx.organization_id, p.id)
        eff = svc.effective_jobs(jobs, p.workflow_revision)
        versions = ctx.db.execute(select(FactoryProductVersion).where(
            FactoryProductVersion.organization_id == ctx.organization_id, FactoryProductVersion.product_id == p.id
        ).order_by(FactoryProductVersion.id)).scalars()
        return {**svc.product_json(p), "versions": [svc.version_json(v) for v in versions],
                "workflow": workflow.template_json(workflow.template(p.workflow_template)),
                "current_jobs": [svc.job_json(eff[s]) for s in sorted(eff)]}

    @router.post("/products/{product_id}/status")
    def change_status(product_id: int, body: StatusIn, ctx: TenantContext = Depends(WRITE), idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        def apply():
            p = svc.load_product(ctx.db, ctx.organization_id, product_id, lock=True)
            return svc.product_json(svc.change_product_status(ctx.db, actor(ctx), p, body.status, body.reason.strip()))
        return idempotent(ctx, "factory.product.status", idempotency_key,
                          {"product_id": product_id, **body.model_dump(mode="json")}, 200, apply)

    # -- versions ------------------------------------------------------------------------------------------------------
    @router.get("/products/{product_id}/versions")
    def list_versions(product_id: int, ctx: TenantContext = Depends(READ)):
        p = svc.load_product(ctx.db, ctx.organization_id, product_id)
        rows = ctx.db.execute(select(FactoryProductVersion).where(
            FactoryProductVersion.organization_id == ctx.organization_id, FactoryProductVersion.product_id == p.id
        ).order_by(FactoryProductVersion.id)).scalars()
        return {"items": [svc.version_json(v) for v in rows]}

    @router.post("/products/{product_id}/versions", status_code=201)
    def create_version(product_id: int, body: VersionIn, ctx: TenantContext = Depends(WRITE), idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        def apply():
            p = svc.load_product(ctx.db, ctx.organization_id, product_id, lock=True)
            return svc.version_json(svc.create_version(ctx.db, actor(ctx), p, body.version.strip(), body.notes))
        return idempotent(ctx, "factory.version.create", idempotency_key,
                          {"product_id": product_id, **body.model_dump(mode="json")}, 201, apply)

    # -- workflow and jobs ---------------------------------------------------------------------------------------------
    @router.post("/products/{product_id}/workflow/start", status_code=201)
    def start_workflow(product_id: int, body: StartIn, ctx: TenantContext = Depends(WRITE), idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        def apply():
            p = svc.load_product(ctx.db, ctx.organization_id, product_id, lock=True)
            jobs = svc.start_workflow(ctx.db, actor(ctx), p, body.version_id, body.max_attempts)
            return {"product": svc.product_json(p), "jobs": [svc.job_json(j) for j in jobs]}
        return idempotent(ctx, "factory.workflow.start", idempotency_key,
                          {"product_id": product_id, **body.model_dump(mode="json")}, 201, apply)

    @router.post("/products/{product_id}/workflow/rework", status_code=201)
    def rework(product_id: int, body: ReworkIn, ctx: TenantContext = Depends(WRITE), idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        def apply():
            p = svc.load_product(ctx.db, ctx.organization_id, product_id, lock=True)
            jobs = svc.rework(ctx.db, actor(ctx), p, body.station_id, body.reason)
            return {"product": svc.product_json(p), "jobs": [svc.job_json(j) for j in jobs]}
        return idempotent(ctx, "factory.workflow.rework", idempotency_key,
                          {"product_id": product_id, **body.model_dump(mode="json")}, 201, apply)

    @router.get("/products/{product_id}/jobs")
    def list_jobs(product_id: int, ctx: TenantContext = Depends(READ)):
        p = svc.load_product(ctx.db, ctx.organization_id, product_id)
        return {"workflow_revision": p.workflow_revision,
                "items": [svc.job_json(j) for j in svc.jobs_of(ctx.db, ctx.organization_id, p.id)]}

    @router.post("/jobs/{job_id}/transition")
    def transition_job(job_id: int, body: JobTransitionIn, ctx: TenantContext = Depends(WRITE), idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        def apply():
            job = svc.load_job(ctx.db, ctx.organization_id, job_id)
            p = svc.load_product(ctx.db, ctx.organization_id, job.product_id, lock=True)   # one writer per product
            job = svc.load_job(ctx.db, ctx.organization_id, job_id, lock=True)
            return svc.job_json(svc.transition_job(ctx.db, actor(ctx), p, job, body.status, body.reason))
        return idempotent(ctx, "factory.job.transition", idempotency_key,
                          {"job_id": job_id, **body.model_dump(mode="json")}, 200, apply)

    # -- traceability --------------------------------------------------------------------------------------------------
    @router.get("/products/{product_id}/trace-links")
    def list_links(product_id: int, ctx: TenantContext = Depends(READ)):
        p = svc.load_product(ctx.db, ctx.organization_id, product_id)
        rows = list(ctx.db.execute(select(FactoryTraceLink).where(
            FactoryTraceLink.organization_id == ctx.organization_id, FactoryTraceLink.product_id == p.id
        ).order_by(FactoryTraceLink.id)).scalars())
        nodes = {trace.Node(r.from_type, r.from_id) for r in rows} | {trace.Node(r.to_type, r.to_id) for r in rows}
        links = [trace.Link(trace.Node(r.from_type, r.from_id), r.relation, trace.Node(r.to_type, r.to_id)) for r in rows]
        return {"items": [svc.link_json(r) for r in rows],
                "orphans": [{"type": n.type, "id": n.id} for n in trace.orphans(nodes, links)]}

    @router.post("/products/{product_id}/trace-links", status_code=201)
    def add_link(product_id: int, body: TraceLinkIn, ctx: TenantContext = Depends(WRITE), idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        def apply():
            p = svc.load_product(ctx.db, ctx.organization_id, product_id, lock=True)
            return svc.link_json(svc.add_trace_link(ctx.db, actor(ctx), p, body.from_type, body.from_id, body.relation,
                                                    body.to_type, body.to_id))
        return idempotent(ctx, "factory.trace.link", idempotency_key,
                          {"product_id": product_id, **body.model_dump(mode="json")}, 201, apply)

    # -- control room read models --------------------------------------------------------------------------------------
    @router.get("/overview")
    def overview(ctx: TenantContext = Depends(READ)):
        data = svc.station_overview(ctx.db, ctx.organization_id)
        # Figures whose source does not exist yet are reported as unavailable (null + reason), never as 0.
        unavailable = {k: None for k in ("prototypes_produced", "successful_builds", "failed_builds",
                                         "products_awaiting_approval", "verification_failures", "release_candidates",
                                         "completed_deliveries", "average_lead_time_hours")}
        return {**data, "kpis": {"active_products": data["product_counts"]["active"],
                                 "active_jobs": data["job_counts"]["running"] + data["job_counts"]["waiting"],
                                 **unavailable},
                "unavailable_reason": "recorded by later factory increments (prototypes, builds, verification, releases)",
                "source": "factory_jobs + factory_events (database)", "generated_at": now_utc().isoformat(),
                "delivery": "polling"}

    @router.get("/events")
    def list_events(ctx: TenantContext = Depends(READ), cursor: str | None = Query(default=None),
                    limit: int = Query(default=50, ge=1, le=200), product_id: int | None = Query(default=None)):
        after = decode_cursor(cursor)
        q = select(FactoryEvent).where(FactoryEvent.organization_id == ctx.organization_id)
        if product_id is not None:
            svc.load_product(ctx.db, ctx.organization_id, product_id)
            q = q.where(FactoryEvent.product_id == product_id)
        if after is not None:
            q = q.where(FactoryEvent.seq > after)
        rows = list(ctx.db.execute(q.order_by(FactoryEvent.seq).limit(limit + 1)).scalars())
        more = len(rows) > limit
        rows = rows[:limit]
        last = rows[-1].seq if rows else after
        return {"items": [svc.event_json(e) for e in rows], "next_cursor": encode_cursor(last) if last else None,
                "has_more": more}

    return router


__all__ = ["create_factory_router", "ProblemError"]
