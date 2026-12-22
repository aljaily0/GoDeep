"""REST /api/v1 endpoints for the enterprise core: audit events and approvals."""
from __future__ import annotations

import json
import re
import uuid
from typing import Callable

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_db
from app.enterprise_core import (
    BINDING_FIELDS, CURRENT_POLICY_VERSION, DEFAULT_APPROVAL_TTL, RESERVED_OPERATION_PREFIXES, TenantContext, append_audit_event,
    build_tenant_dependencies, consume_approval, decode_cursor, enqueue_outbox_event, encode_cursor,
    idempotency_lookup, idempotency_store, request_fingerprint, verify_audit_chain,
)
from app.models import EnterpriseApproval, EnterpriseAuditEvent, now_utc
from app.problem import ProblemError

# Engineering plan approvals (Phase 3) are created already decided by their dedicated endpoint, bound to the plan
# version + digest; the generic request / grant / reject / consume routes never touch them.
ENGINEERING_OPERATION_PREFIX = "engineering."

_DIGEST = r"^sha256:[0-9a-f]{64}$"
APPROVAL_STATUSES = ("pending", "granted", "rejected")   # values ever stored in enterprise_approvals.status


def _utc(value: datetime | None) -> datetime | None:
    """Naive ISO timestamps are interpreted as UTC."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class ApprovalRequestIn(BaseModel):
    operation: str = Field(min_length=3, max_length=120, pattern=r"^[a-z][a-z0-9_.]*$")
    target_type: str = Field(min_length=2, max_length=80)
    target_id: str = Field(min_length=1, max_length=80)
    artifact_digest: str = Field(pattern=_DIGEST)
    policy_version: str = Field(min_length=1, max_length=40)
    ttl_seconds: int | None = Field(default=None, ge=60, le=7 * 24 * 3600)  # default 24h


class ApprovalDecisionIn(BaseModel):
    """Caller must restate the exact binding it is deciding on; any mismatch is rejected."""
    operation: str
    target_type: str
    target_id: str
    artifact_digest: str = Field(pattern=_DIGEST)
    policy_version: str
    reason: str = Field(default="", max_length=1000)


def audit_json(e: EnterpriseAuditEvent) -> dict:
    return {"id": e.id, "organization_id": e.organization_id, "seq": e.seq, "actor_user_id": e.actor_user_id,
            "action": e.action, "target_type": e.target_type, "target_id": e.target_id,
            "details": json.loads(e.details or "{}"), "correlation_id": e.correlation_id,
            "occurred_at": e.occurred_at.isoformat(), "prev_hash": e.prev_hash, "event_hash": e.event_hash}


def approval_json(a: EnterpriseApproval) -> dict:
    return {"id": a.id, "organization_id": a.organization_id, "operation": a.operation,
            "target_type": a.target_type, "target_id": a.target_id, "artifact_digest": a.artifact_digest,
            "policy_version": a.policy_version, "status": a.status, "requested_by": a.requested_by,
            "decided_by": a.decided_by, "decision_reason": a.decision_reason,
            "created_at": a.created_at.isoformat(), "decided_at": a.decided_at.isoformat() if a.decided_at else None,
            "expires_at": a.expires_at.isoformat() if a.expires_at else None,
            "consumed_at": a.consumed_at.isoformat() if a.consumed_at else None, "consumed_by": a.consumed_by}


def create_router(current_user: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/v1/organizations/{organization_id}", tags=["enterprise-v1"])

    _tenant, require_permission = build_tenant_dependencies(current_user)

    # ---- audit ----
    @router.get("/audit-events")
    def list_audit_events(limit: int = Query(50, ge=1, le=200), cursor: str | None = None,
                          action: str | None = Query(None, min_length=1, max_length=120,
                                                     description="Exact action; a trailing '*' makes it a prefix match"),
                          actor_user_id: int | None = Query(None, ge=1),
                          target_type: str | None = Query(None, min_length=1, max_length=80),
                          since: datetime | None = Query(None, description="ISO 8601, inclusive"),
                          until: datetime | None = Query(None, description="ISO 8601, inclusive"),
                          ctx: TenantContext = Depends(require_permission("audit.read"))):
        after = decode_cursor(cursor)
        since, until = _utc(since), _utc(until)
        if since is not None and until is not None and since > until:
            raise ProblemError(422, "invalid_time_range", "'since' must not be after 'until'")
        q = select(EnterpriseAuditEvent).where(EnterpriseAuditEvent.organization_id == ctx.organization_id)
        if after is not None:
            q = q.where(EnterpriseAuditEvent.seq < after)
        if action is not None:
            if action.endswith("*"):
                q = q.where(EnterpriseAuditEvent.action.startswith(action[:-1], autoescape=True))
            else:
                q = q.where(EnterpriseAuditEvent.action == action)
        if actor_user_id is not None:
            q = q.where(EnterpriseAuditEvent.actor_user_id == actor_user_id)
        if target_type is not None:
            q = q.where(EnterpriseAuditEvent.target_type == target_type)
        if since is not None:
            q = q.where(EnterpriseAuditEvent.occurred_at >= since)
        if until is not None:
            q = q.where(EnterpriseAuditEvent.occurred_at <= until)
        rows = ctx.db.execute(q.order_by(EnterpriseAuditEvent.seq.desc()).limit(limit + 1)).scalars().all()
        page = rows[:limit]
        return {"items": [audit_json(r) for r in page],
                "next_cursor": encode_cursor(page[-1].seq) if len(rows) > limit else None}

    @router.get("/audit-events/verify")
    def verify_audit(ctx: TenantContext = Depends(require_permission("audit.read"))):
        return verify_audit_chain(ctx.db, ctx.organization_id)

    # ---- approvals ----
    def _get_approval(ctx: TenantContext, approval_id: str) -> EnterpriseApproval:
        row = ctx.db.get(EnterpriseApproval, approval_id)
        if row is None or row.organization_id != ctx.organization_id:
            raise ProblemError(404, "approval_not_found", "Approval not found")
        return row

    @router.post("/approvals", status_code=201)
    def request_approval(body: ApprovalRequestIn, ctx: TenantContext = Depends(require_permission("tasks.create")),
                         idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        if not idempotency_key:
            raise ProblemError(428, "idempotency_key_required", "An Idempotency-Key header is required")
        if not re.match(r"^[A-Za-z0-9._:-]{8,200}$", idempotency_key):
            raise ProblemError(400, "idempotency_key_invalid", "Idempotency-Key must match [A-Za-z0-9._:-]{8,200}")
        fp = request_fingerprint(body.model_dump())
        stored = idempotency_lookup(ctx.db, ctx, "approvals.request", idempotency_key, fp)
        if stored:
            return JSONResponse(stored[1], status_code=stored[0], headers={"Idempotent-Replay": "true"})
        if body.operation.startswith(ENGINEERING_OPERATION_PREFIX):
            raise ProblemError(403, "operation_reserved", "This operation is requested only by its dedicated endpoint")
        if body.policy_version != CURRENT_POLICY_VERSION:
            raise ProblemError(409, "policy_version_mismatch",
                               f"Current policy version is {CURRENT_POLICY_VERSION}")
        binding = body.model_dump(exclude={"ttl_seconds"})
        ttl = timedelta(seconds=body.ttl_seconds) if body.ttl_seconds else DEFAULT_APPROVAL_TTL
        row = EnterpriseApproval(id=str(uuid.uuid4()), organization_id=ctx.organization_id, status="pending",
                                 requested_by=ctx.user.id, expires_at=now_utc() + ttl, **binding)
        ctx.db.add(row)
        ctx.db.flush()
        append_audit_event(ctx.db, ctx.organization_id, ctx.user.id, "approval.requested", "approval", row.id,
                           body.model_dump())
        enqueue_outbox_event(ctx.db, ctx.organization_id, "aurora.approval.requested.v1", "approval", row.id,
                             approval_json(row))
        out = approval_json(row)
        idempotency_store(ctx.db, ctx, "approvals.request", idempotency_key, fp, 201, out)
        try:
            ctx.db.commit()
        except IntegrityError:  # concurrent duplicate key
            ctx.db.rollback()
            raise ProblemError(409, "idempotency_conflict", "A request with this Idempotency-Key is in progress")
        return JSONResponse(out, status_code=201)

    @router.get("/approvals")
    def list_approvals(limit: int = Query(50, ge=1, le=200), cursor: str | None = None,
                       status: str | None = Query(None, pattern=r"^(pending|granted|rejected)$"),
                       ctx: TenantContext = Depends(require_permission("tasks.read"))):
        # Cursor is the created-order rank; ids are UUIDs, so page on (created_at, id) via rank offset.
        after = decode_cursor(cursor) or 0
        q = select(EnterpriseApproval).where(EnterpriseApproval.organization_id == ctx.organization_id)
        if status is not None:
            q = q.where(EnterpriseApproval.status == status)
        rows = ctx.db.execute(
            q.order_by(EnterpriseApproval.created_at, EnterpriseApproval.id).offset(after).limit(limit + 1)
        ).scalars().all()
        return {"items": [approval_json(r) for r in rows[:limit]],
                "next_cursor": encode_cursor(after + limit) if len(rows) > limit else None}

    # Declared before /approvals/{approval_id} so "summary" is never treated as an approval id.
    @router.get("/approvals/summary")
    def approvals_summary(ctx: TenantContext = Depends(require_permission("tasks.read"))):
        found = dict(ctx.db.execute(
            select(EnterpriseApproval.status, func.count(EnterpriseApproval.id))
            .where(EnterpriseApproval.organization_id == ctx.organization_id)
            .group_by(EnterpriseApproval.status)).all())
        counts = {st: int(found.pop(st, 0)) for st in APPROVAL_STATUSES}
        counts.update({k: int(v) for k, v in found.items()})
        return {"counts": counts, "total": sum(counts.values())}

    @router.get("/approvals/{approval_id}")
    def get_approval(approval_id: str, ctx: TenantContext = Depends(require_permission("tasks.read"))):
        return approval_json(_get_approval(ctx, approval_id))

    def _decide(approval_id: str, body: ApprovalDecisionIn, ctx: TenantContext, outcome: str):
        # Row lock on PostgreSQL so two concurrent decisions cannot both succeed.
        row = ctx.db.execute(select(EnterpriseApproval).where(
            EnterpriseApproval.id == approval_id,
            EnterpriseApproval.organization_id == ctx.organization_id).with_for_update()).scalar_one_or_none()
        if row is None:
            raise ProblemError(404, "approval_not_found", "Approval not found")
        if row.operation.startswith(ENGINEERING_OPERATION_PREFIX):
            raise ProblemError(403, "operation_reserved", "This operation is decided only by its dedicated endpoint")
        if row.requested_by == ctx.user.id:
            append_audit_event(ctx.db, ctx.organization_id, ctx.user.id, "approval.self_decision_denied",
                               "approval", row.id, {"attempted": outcome})
            ctx.db.commit()
            raise ProblemError(403, "self_approval_forbidden", "Requesters cannot decide their own approval")
        if outcome == "granted":   # I3B-1: the producer of an agent result may not grant its approval
            from app.agent_kernel import check_result_grantor
            why = check_result_grantor(ctx.db, ctx.organization_id, row.operation, row.target_id, ctx.user.id)
            if why:
                append_audit_event(ctx.db, ctx.organization_id, ctx.user.id, "approval.producer_grant_denied",
                                   "approval", row.id, {"reason": why})
                ctx.db.commit()
                raise ProblemError(403, "producer_cannot_grant", why.capitalize())
        if row.status != "pending":
            raise ProblemError(409, "approval_already_decided", f"Approval is already {row.status}")
        if row.expires_at is None or (row.expires_at if row.expires_at.tzinfo else
                                      row.expires_at.replace(tzinfo=timezone.utc)) <= now_utc():
            raise ProblemError(409, "approval_expired", "Approval request has expired")
        mismatched = [f for f in ("operation", "target_type", "target_id", "artifact_digest", "policy_version")
                      if getattr(body, f) != getattr(row, f)]
        if not mismatched and row.policy_version != CURRENT_POLICY_VERSION:
            mismatched = ["policy_version"]
        if mismatched:
            append_audit_event(ctx.db, ctx.organization_id, ctx.user.id, "approval.binding_mismatch",
                               "approval", row.id, {"fields": mismatched, "attempted": outcome})
            ctx.db.commit()
            raise ProblemError(409, "approval_binding_mismatch",
                               "Decision does not match approval binding: " + ", ".join(mismatched))
        row.status, row.decided_by, row.decided_at, row.decision_reason = outcome, ctx.user.id, now_utc(), body.reason
        append_audit_event(ctx.db, ctx.organization_id, ctx.user.id, f"approval.{outcome}", "approval", row.id,
                           {"reason": body.reason, "artifact_digest": row.artifact_digest,
                            "policy_version": row.policy_version, "operation": row.operation})
        enqueue_outbox_event(ctx.db, ctx.organization_id, f"aurora.approval.{outcome}.v1", "approval", row.id,
                             approval_json(row))
        ctx.db.commit()
        return approval_json(row)

    @router.post("/approvals/{approval_id}/grant")
    def grant_approval(approval_id: str, body: ApprovalDecisionIn,
                       ctx: TenantContext = Depends(require_permission("tasks.approve"))):
        return _decide(approval_id, body, ctx, "granted")

    @router.post("/approvals/{approval_id}/reject")
    def reject_approval(approval_id: str, body: ApprovalDecisionIn,
                        ctx: TenantContext = Depends(require_permission("tasks.approve"))):
        return _decide(approval_id, body, ctx, "rejected")

    @router.post("/approvals/{approval_id}/consume")
    def consume(approval_id: str, body: ApprovalDecisionIn,
                ctx: TenantContext = Depends(require_permission("tasks.update"))):
        """Single-use: re-checks status, expiry, policy version and the exact binding at use time.
        Operations owned by a dedicated endpoint (e.g. agent.result.approve) cannot be consumed here (I3B-2)."""
        if body.operation.startswith(RESERVED_OPERATION_PREFIXES):
            raise ProblemError(403, "operation_reserved", "This operation is consumed only by its dedicated endpoint")
        row = consume_approval(ctx.db, ctx.organization_id, ctx.user.id, approval_id,
                               {f: getattr(body, f) for f in BINDING_FIELDS})
        ctx.db.commit()
        return approval_json(row)

    return router
