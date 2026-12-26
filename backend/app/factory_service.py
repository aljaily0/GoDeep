"""Software Product Manufacturing Center: domain service (Increment B foundation).

The ONLY place that changes factory state. The rules are the kernel's (`aurora.factory`: workflow DAG, lifecycle and job
transition tables, traceability); this module applies them to tenant rows and records, in ONE transaction per operation:
  * the change itself,
  * a hash-chained tenant audit event (`append_audit_event`),
  * a registered outbox event `aurora.factory.<name>.v1` (fail-closed contract), and
  * the same event in the append-only `factory_events` timeline (same id as the outbox event).
Callers commit. Every query is scoped by organization_id (RLS is the second line on PostgreSQL).
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aurora.factory import families, lifecycle, stations, trace, workflow
from app.enterprise_core import append_audit_event, enqueue_outbox_event
from app.models import (
    EngineeringRepository, ExecutionArtifact, FactoryEvent, FactoryJob, FactoryProduct, FactoryProductVersion,
    FactoryTraceLink, KernelAgentExecution, Product, SoftwareProject, Task, VerificationRecord, now_utc)
from app.problem import ProblemError, get_correlation_id

KEY_RE = re.compile(r"^[a-z][a-z0-9-]{1,59}$")
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+-]{0,39}$")
GATE_STATIONS = frozenset(s.id for s in stations.STATIONS if s.human_gate or s.independent)


@dataclass(frozen=True)
class Actor:
    organization_id: int
    user_id: int | None
    actor_type: str = "user"


def _err(status: int, code: str, message: str) -> ProblemError:
    return ProblemError(status, code, message)


def _dumps(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


# --- event recording ----------------------------------------------------------------------------------------------------
def record(db: Session, actor: Actor, product: FactoryProduct, name: str, result: str, extra: dict, *,
           audit_action: str, audit_target: tuple[str, object], version_id: int | None = None,
           job: FactoryJob | None = None, evidence_ref: str | None = None) -> FactoryEvent:
    """Audit + outbox + timeline for one factory event (caller's transaction)."""
    trace_id = get_correlation_id() or str(uuid.uuid4())
    payload = {"product_id": product.id, "organization_id": actor.organization_id, "trace_id": trace_id,
               "actor_type": actor.actor_type, "result": result, **extra}
    append_audit_event(db, actor.organization_id, actor.user_id, audit_action, audit_target[0], audit_target[1], payload)
    out = enqueue_outbox_event(db, actor.organization_id, f"aurora.factory.{name}.v1", "factory_product", product.id, payload)
    # the audit append above holds the per-organization lock, so the timeline sequence is race-free
    seq = (db.execute(select(func.max(FactoryEvent.seq)).where(
        FactoryEvent.organization_id == actor.organization_id)).scalar() or 0) + 1
    ev = FactoryEvent(
        id=out.id, organization_id=actor.organization_id, seq=seq, product_id=product.id, version_id=version_id,
        job_id=job.id if job else None, station_id=job.station_id if job else None, event_type=f"aurora.factory.{name}.v1",
        result=result, actor_type=actor.actor_type, actor_user_id=actor.user_id, trace_id=trace_id,
        evidence_ref=evidence_ref, details=_dumps(extra), occurred_at=now_utc())
    db.add(ev)
    db.flush()
    return ev


# --- loading ------------------------------------------------------------------------------------------------------------
def load_product(db: Session, org: int, product_id: int, *, lock: bool = False) -> FactoryProduct:
    q = select(FactoryProduct).where(FactoryProduct.id == product_id, FactoryProduct.organization_id == org)
    if lock:
        q = q.with_for_update().execution_options(populate_existing=True)
    row = db.execute(q).scalar_one_or_none()
    if row is None:
        raise _err(404, "product_not_found", "Product not found")
    return row


def load_job(db: Session, org: int, job_id: int, *, lock: bool = False) -> FactoryJob:
    q = select(FactoryJob).where(FactoryJob.id == job_id, FactoryJob.organization_id == org)
    if lock:
        q = q.with_for_update().execution_options(populate_existing=True)
    row = db.execute(q).scalar_one_or_none()
    if row is None:
        raise _err(404, "job_not_found", "Job not found")
    return row


def jobs_of(db: Session, org: int, product_id: int) -> list[FactoryJob]:
    return list(db.execute(select(FactoryJob).where(
        FactoryJob.organization_id == org, FactoryJob.product_id == product_id
    ).order_by(FactoryJob.workflow_revision, FactoryJob.station_id)).scalars())


def effective_jobs(jobs: list[FactoryJob], revision: int) -> dict[str, FactoryJob]:
    """Per station, the job of the highest workflow revision <= `revision` (rework redoes only part of the graph)."""
    out: dict[str, FactoryJob] = {}
    for j in jobs:
        if j.workflow_revision <= revision and (j.station_id not in out or j.workflow_revision > out[j.station_id].workflow_revision):
            out[j.station_id] = j
    return out


def _same_org(db: Session, model, org_col, org: int, row_id: int | None, code: str, label: str) -> None:
    if row_id is None:
        return
    found = db.execute(select(model.id).where(model.id == row_id, org_col == org)).scalar_one_or_none()
    if found is None:
        raise _err(422, code, f"{label} not found in this organization")


# --- products -----------------------------------------------------------------------------------------------------------
def create_product(db: Session, actor: Actor, *, key: str, name: str, description: str, family: str, workflow_template: str,
                   classification: str, business_product_id: int | None, legacy_software_project_id: int | None,
                   repository_id: int | None) -> FactoryProduct:
    org = actor.organization_id
    if not KEY_RE.match(key):
        raise _err(422, "invalid_key", "key must be 2-60 lowercase letters, digits or '-' and start with a letter")
    try:
        families.family(family)
    except KeyError:
        raise _err(422, "unknown_family", "Unknown product family") from None
    try:
        workflow.validate(workflow.template(workflow_template))
    except workflow.WorkflowError as exc:
        raise _err(422, exc.code, str(exc)) from None
    _same_org(db, Product, Product.company_id, org, business_product_id, "business_product_not_found", "Business product")
    _same_org(db, SoftwareProject, SoftwareProject.company_id, org, legacy_software_project_id,
              "legacy_project_not_found", "Legacy software project")
    _same_org(db, EngineeringRepository, EngineeringRepository.organization_id, org, repository_id,
              "repository_not_found", "Repository")
    if db.execute(select(FactoryProduct.id).where(FactoryProduct.organization_id == org,
                                                  FactoryProduct.key == key)).scalar_one_or_none() is not None:
        raise _err(409, "product_key_exists", "A product with this key already exists")
    row = FactoryProduct(
        organization_id=org, key=key, name=name, description=description, family=family,
        workflow_template=workflow_template, workflow_revision=0, status="draft", classification=classification,
        business_product_id=business_product_id, legacy_software_project_id=legacy_software_project_id,
        repository_id=repository_id, created_by=actor.user_id)
    db.add(row)
    db.flush()
    record(db, actor, row, "product_created", "created",
           {"key": key, "family": family, "workflow_template": workflow_template},
           audit_action="factory.product.created", audit_target=("factory_product", row.id))
    return row


def change_product_status(db: Session, actor: Actor, product: FactoryProduct, target: str, reason: str) -> FactoryProduct:
    try:
        lifecycle.check_product_transition(product.status, target)
    except lifecycle.TransitionError as exc:
        raise _err(409, exc.code, str(exc)) from None
    previous, product.status, product.updated_at = product.status, target, now_utc()
    record(db, actor, product, "product_status_changed", target,
           {"from_status": previous, "to_status": target, "reason": reason},
           audit_action="factory.product.status_changed", audit_target=("factory_product", product.id))
    return product


def create_version(db: Session, actor: Actor, product: FactoryProduct, version: str, notes: str) -> FactoryProductVersion:
    if not VERSION_RE.match(version):
        raise _err(422, "invalid_version", "version must be 1-40 characters of [0-9A-Za-z.+-]")
    if product.status in ("retired", "cancelled"):
        raise _err(409, "product_closed", "The product is retired or cancelled")
    if db.execute(select(FactoryProductVersion.id).where(
            FactoryProductVersion.organization_id == actor.organization_id, FactoryProductVersion.product_id == product.id,
            FactoryProductVersion.version == version)).scalar_one_or_none() is not None:
        raise _err(409, "version_exists", "This version already exists")
    row = FactoryProductVersion(organization_id=actor.organization_id, product_id=product.id, version=version,
                                status="draft", notes=notes, created_by=actor.user_id)
    db.add(row)
    db.flush()
    record(db, actor, product, "version_created", "created", {"version_id": row.id, "version": version},
           audit_action="factory.version.created", audit_target=("factory_product_version", row.id), version_id=row.id)
    return row


# --- workflow -----------------------------------------------------------------------------------------------------------
def start_workflow(db: Session, actor: Actor, product: FactoryProduct, version_id: int | None,
                   max_attempts: int) -> list[FactoryJob]:
    org = actor.organization_id
    if product.status not in ("draft", "active"):
        raise _err(409, "product_not_startable", f"A {product.status} product cannot start a workflow")
    if jobs_of(db, org, product.id):
        raise _err(409, "workflow_already_started", "The workflow has already been started")
    if version_id is not None:
        _same_org_version(db, org, product.id, version_id)
    if not 1 <= max_attempts <= lifecycle.MAX_ATTEMPTS_CAP:
        raise _err(422, "invalid_max_attempts", f"max_attempts must be 1..{lifecycle.MAX_ATTEMPTS_CAP}")
    tpl = workflow.template(product.workflow_template)
    order = workflow.validate(tpl)
    ready = set(workflow.ready_stations(tpl, []))
    now = now_utc()
    created = []
    for sid in order:
        j = FactoryJob(organization_id=org, product_id=product.id, version_id=version_id, station_id=sid,
                       workflow_revision=product.workflow_revision, status="ready" if sid in ready else "pending",
                       attempt=0, max_attempts=max_attempts, queued_at=now if sid in ready else None)
        db.add(j)
        created.append(j)
    if product.status == "draft":
        product.status = "active"
    product.updated_at = now
    db.flush()
    record(db, actor, product, "workflow_started", "started",
           {"workflow_revision": product.workflow_revision, "stations": order, "template": tpl.id},
           audit_action="factory.workflow.started", audit_target=("factory_product", product.id), version_id=version_id)
    return created


def _same_org_version(db: Session, org: int, product_id: int, version_id: int) -> None:
    if db.execute(select(FactoryProductVersion.id).where(
            FactoryProductVersion.id == version_id, FactoryProductVersion.organization_id == org,
            FactoryProductVersion.product_id == product_id)).scalar_one_or_none() is None:
        raise _err(422, "version_not_found", "Version not found for this product")


def _promote_ready(db: Session, product: FactoryProduct, now) -> list[FactoryJob]:
    """pending -> ready for every station whose predecessors' effective jobs are all completed."""
    tpl = workflow.template(product.workflow_template)
    eff = effective_jobs(jobs_of(db, product.organization_id, product.id), product.workflow_revision)
    done = [s for s, j in eff.items() if j.status == "completed"]
    active = [s for s, j in eff.items() if j.status != "pending"]
    promoted = []
    for sid in workflow.ready_stations(tpl, done, active):
        j = eff.get(sid)
        if j is not None and j.status == "pending":
            j.status, j.queued_at, j.updated_at = "ready", now, now
            promoted.append(j)
    return promoted


def _predecessors_done(db: Session, product: FactoryProduct, job: FactoryJob) -> bool:
    tpl = workflow.template(product.workflow_template)
    eff = effective_jobs(jobs_of(db, product.organization_id, product.id), product.workflow_revision)
    return all(eff.get(p) is not None and eff[p].status == "completed" for p in workflow.predecessors(tpl)[job.station_id])


def transition_job(db: Session, actor: Actor, product: FactoryProduct, job: FactoryJob, target: str,
                   reason: str | None) -> FactoryJob:
    if product.status != "active":
        raise _err(409, "product_not_active", f"Jobs of a {product.status} product cannot change")
    if job.workflow_revision != product.workflow_revision and job.status not in lifecycle.TERMINAL_JOB:
        raise _err(409, "job_superseded", "This job belongs to a superseded workflow revision")
    if target == "completed" and job.station_id in GATE_STATIONS:
        # human-gate and independent stations close only through their decision/verification endpoints (later increments)
        raise _err(409, "gate_requires_decision",
                   f"Station {job.station_id} completes only through its recorded decision or independent verification")
    if target == "ready" and not _predecessors_done(db, product, job):
        # readiness follows the DAG: a job becomes ready only when every predecessor station is completed
        raise _err(409, "dependencies_pending", f"Station {job.station_id} still has unfinished predecessor stations")
    try:
        t = lifecycle.check_job_transition(job.status, target, attempt=job.attempt, max_attempts=job.max_attempts,
                                           reason=reason)
    except lifecycle.TransitionError as exc:
        raise _err(409, exc.code, str(exc)) from None
    now = now_utc()
    previous = job.status
    job.status, job.attempt, job.updated_at = t.status, t.attempt, now
    job.reason = (reason or "").strip()
    if target == "running" and previous == "ready":
        job.started_at, job.ended_at = now, None
    if target in ("completed", "failed", "cancelled"):
        job.ended_at = now
    if target == "ready":
        job.queued_at = now
    db.flush()
    record(db, actor, product, "job_transitioned", target,
           {"job_id": job.id, "station_id": job.station_id, "from_status": previous, "to_status": target,
            "attempt": job.attempt, "retry": t.is_retry, "reason": job.reason},
           audit_action="factory.job.transitioned", audit_target=("factory_job", job.id), version_id=job.version_id, job=job)
    if target == "completed":
        for nxt in _promote_ready(db, product, now):
            db.flush()
            record(db, actor, product, "job_transitioned", "ready",
                   {"job_id": nxt.id, "station_id": nxt.station_id, "from_status": "pending", "to_status": "ready",
                    "attempt": nxt.attempt, "retry": False, "reason": f"predecessors completed ({job.station_id})"},
                   audit_action="factory.job.transitioned", audit_target=("factory_job", nxt.id),
                   version_id=nxt.version_id, job=nxt)
    return job


def rework(db: Session, actor: Actor, product: FactoryProduct, station_id: str, reason: str) -> list[FactoryJob]:
    if product.status != "active":
        raise _err(409, "product_not_active", "Rework needs an active product")
    if not reason.strip():
        raise _err(422, "reason_required", "A reason is required for rework")
    tpl = workflow.template(product.workflow_template)
    try:
        revision, redo = workflow.plan_rework(tpl, station_id, product.workflow_revision)
    except workflow.WorkflowError as exc:
        raise _err(409 if exc.code == "rework_limit_reached" else 422, exc.code, str(exc)) from None
    org, now = actor.organization_id, now_utc()
    all_jobs = jobs_of(db, org, product.id)
    eff = effective_jobs(all_jobs, product.workflow_revision)
    for sid in redo:                               # superseded open jobs are cancelled (history kept)
        j = eff.get(sid)
        if j is not None and j.status not in lifecycle.TERMINAL_JOB:
            j.status, j.reason, j.ended_at, j.updated_at = "cancelled", f"superseded by rework revision {revision}", now, now
    product.workflow_revision, product.updated_at = revision, now
    version_id = next((j.version_id for j in all_jobs if j.version_id is not None), None)
    max_attempts = max((j.max_attempts for j in all_jobs), default=lifecycle.DEFAULT_MAX_ATTEMPTS)
    created = []
    for sid in redo:
        j = FactoryJob(organization_id=org, product_id=product.id, version_id=version_id, station_id=sid,
                       workflow_revision=revision, status="pending", attempt=0, max_attempts=max_attempts)
        db.add(j)
        created.append(j)
    db.flush()
    _promote_ready(db, product, now)
    record(db, actor, product, "workflow_started", "rework",
           {"workflow_revision": revision, "stations": redo, "template": tpl.id, "rework_from": station_id,
            "reason": reason.strip()},
           audit_action="factory.workflow.rework", audit_target=("factory_product", product.id))
    return created


# --- traceability -------------------------------------------------------------------------------------------------------
# Node types whose records exist in this increment, with how to prove the referenced record belongs to the tenant/product.
def _resolver(db: Session, org: int, product_id: int, node_type: str, node_id: str) -> bool:
    try:
        ident = int(node_id)
    except ValueError:
        return False
    if node_type == "product_version":
        q = select(FactoryProductVersion.id).where(FactoryProductVersion.id == ident, FactoryProductVersion.organization_id == org,
                                                   FactoryProductVersion.product_id == product_id)
    elif node_type == "job":
        q = select(FactoryJob.id).where(FactoryJob.id == ident, FactoryJob.organization_id == org,
                                        FactoryJob.product_id == product_id)
    elif node_type == "task":
        q = select(Task.id).where(Task.id == ident, Task.company_id == org)
    elif node_type == "execution":
        q = select(KernelAgentExecution.id).where(KernelAgentExecution.id == ident, KernelAgentExecution.organization_id == org)
    elif node_type == "artifact":
        q = select(ExecutionArtifact.id).where(ExecutionArtifact.id == ident, ExecutionArtifact.organization_id == org)
    elif node_type == "verification":
        q = select(VerificationRecord.id).where(VerificationRecord.id == ident, VerificationRecord.organization_id == org)
    else:
        raise _err(422, "node_type_not_available", f"{node_type} records are not available yet in this installation")
    return db.execute(q).scalar_one_or_none() is not None


AVAILABLE_NODE_TYPES = ("product_version", "job", "task", "execution", "artifact", "verification")


def add_trace_link(db: Session, actor: Actor, product: FactoryProduct, from_type: str, from_id: str, relation: str,
                   to_type: str, to_id: str) -> FactoryTraceLink:
    try:
        trace.check_link(from_type, relation, to_type, from_id, to_id)
    except trace.TraceError as exc:
        raise _err(422, exc.code, str(exc)) from None
    org = actor.organization_id
    for t, i in ((from_type, from_id), (to_type, to_id)):
        if not _resolver(db, org, product.id, t, i):
            raise _err(422, "trace_node_not_found", f"{t} {i} not found for this product")
    if db.execute(select(FactoryTraceLink.id).where(
            FactoryTraceLink.organization_id == org, FactoryTraceLink.product_id == product.id,
            FactoryTraceLink.from_type == from_type, FactoryTraceLink.from_id == from_id,
            FactoryTraceLink.relation == relation, FactoryTraceLink.to_type == to_type,
            FactoryTraceLink.to_id == to_id)).scalar_one_or_none() is not None:
        raise _err(409, "trace_link_exists", "This trace link already exists")
    row = FactoryTraceLink(organization_id=org, product_id=product.id, from_type=from_type, from_id=from_id,
                           relation=relation, to_type=to_type, to_id=to_id, created_by=actor.user_id)
    db.add(row)
    db.flush()
    record(db, actor, product, "trace_linked", "linked",
           {"link_id": row.id, "from_type": from_type, "from_id": from_id, "relation": relation, "to_type": to_type,
            "to_id": to_id},
           audit_action="factory.trace.linked", audit_target=("factory_trace_link", row.id))
    return row


# --- read models --------------------------------------------------------------------------------------------------------
def product_json(p: FactoryProduct) -> dict:
    return {"id": p.id, "key": p.key, "name": p.name, "description": p.description, "family": p.family,
            "workflow_template": p.workflow_template, "workflow_revision": p.workflow_revision, "status": p.status,
            "classification": p.classification, "business_product_id": p.business_product_id,
            "legacy_software_project_id": p.legacy_software_project_id, "repository_id": p.repository_id,
            "created_by": p.created_by, "created_at": _iso(p.created_at), "updated_at": _iso(p.updated_at)}


def version_json(v: FactoryProductVersion) -> dict:
    return {"id": v.id, "product_id": v.product_id, "version": v.version, "status": v.status, "notes": v.notes,
            "created_by": v.created_by, "created_at": _iso(v.created_at)}


def job_json(j: FactoryJob) -> dict:
    return {"id": j.id, "product_id": j.product_id, "version_id": j.version_id, "station_id": j.station_id,
            "workflow_revision": j.workflow_revision, "status": j.status, "attempt": j.attempt,
            "max_attempts": j.max_attempts, "reason": j.reason, "task_id": j.task_id, "assignee_type": j.assignee_type,
            "assignee_ref": j.assignee_ref, "queued_at": _iso(j.queued_at), "started_at": _iso(j.started_at),
            "ended_at": _iso(j.ended_at), "updated_at": _iso(j.updated_at)}


def link_json(l: FactoryTraceLink) -> dict:
    return {"id": l.id, "product_id": l.product_id, "from_type": l.from_type, "from_id": l.from_id,
            "relation": l.relation, "to_type": l.to_type, "to_id": l.to_id, "created_by": l.created_by,
            "created_at": _iso(l.created_at)}


def event_json(e: FactoryEvent) -> dict:
    try:
        details = json.loads(e.details or "{}")
    except ValueError:
        details = {}
    return {"id": e.id, "seq": e.seq, "tenant_id": e.organization_id, "product_id": e.product_id,
            "version_id": e.version_id, "job_id": e.job_id, "station_id": e.station_id, "event_type": e.event_type,
            "result": e.result, "actor_type": e.actor_type, "actor_user_id": e.actor_user_id, "trace_id": e.trace_id,
            "evidence_ref": e.evidence_ref, "details": details, "occurred_at": _iso(e.occurred_at)}


def station_overview(db: Session, org: int) -> dict:
    """Per-station status derived from the CURRENT effective jobs of every product of the organization."""
    products = list(db.execute(select(FactoryProduct).where(FactoryProduct.organization_id == org)).scalars())
    per_station: dict[str, list[lifecycle.JobView]] = {s.id: [] for s in stations.STATIONS}
    jobs_by_product: dict[int, list[FactoryJob]] = {}
    for j in db.execute(select(FactoryJob).where(FactoryJob.organization_id == org)).scalars():
        jobs_by_product.setdefault(j.product_id, []).append(j)
    # failed attempts per job, counted from the append-only timeline (a retried job keeps its failure history)
    failed_events = dict(db.execute(select(FactoryEvent.job_id, func.count()).where(
        FactoryEvent.organization_id == org, FactoryEvent.event_type == "aurora.factory.job_transitioned.v1",
        FactoryEvent.result == "failed").group_by(FactoryEvent.job_id)).all())
    positions = []
    for p in products:
        eff = effective_jobs(jobs_by_product.get(p.id, []), p.workflow_revision)
        for sid, j in eff.items():
            past = failed_events.get(j.id, 0) - (1 if j.status == "failed" else 0)
            per_station[sid].append(lifecycle.JobView(j.status, j.ended_at, max(past, 0)))
        current = [sid for sid, j in eff.items() if j.status in ("ready", "running", "waiting", "blocked", "failed")]
        positions.append({"product_id": p.id, "key": p.key, "name": p.name, "status": p.status,
                          "stations": sorted(current), "workflow_revision": p.workflow_revision})
    out = []
    for s in stations.STATIONS:
        m = lifecycle.station_metrics(per_station[s.id])
        out.append({"station_id": s.id, "status": m.status, "active_jobs": m.active, "queue_depth": m.queued,
                    "blocked": m.blocked, "failures": m.failures, "completed": m.completed, "failure_rate": m.failure_rate})
    counts = {k: 0 for k in lifecycle.PRODUCT_STATUSES}
    for p in products:
        counts[p.status] += 1
    job_counts = {k: 0 for k in lifecycle.JOB_STATUSES}
    for jobs in jobs_by_product.values():
        for j in jobs:
            job_counts[j.status] += 1
    return {"stations": out, "products": positions, "product_counts": counts, "job_counts": job_counts}

