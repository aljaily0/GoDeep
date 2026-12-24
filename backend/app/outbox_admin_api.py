"""Platform-operator administration of DEAD-LETTERED outbox events (docs/01-architecture/platform-architecture/EVENTING.md, "DLQ").

  GET  /api/v1/platform/outbox/dead-letters                       Platform Operator   metadata only, cursor paged, oldest first
  POST /api/v1/platform/outbox/dead-letters/{event_id}/requeue    Platform Operator   Idempotency-Key + reason required

Authorization is the same server-side rule as the platform provider switch (AURORA_PLATFORM_OPERATOR_USER_IDS, fail closed): a
tenant role grants nothing. A non-operator attempt on the requeue route is denied AND recorded (append-only
`outbox_requeue_events`, outcome 'denied'). A successful requeue clears `dead_lettered_at` / `attempts` / `last_error` so the relay
retries the event (and releases the later events of its aggregate that were HELD behind it), and is recorded (outcome 'applied')
with the actor, the reason, the previous attempt count / error class and the correlation id. Nothing here ever returns or logs an
event payload: only ids, types, counters and timestamps.

Cross-tenant reads/writes use the audited `platform_outbox_admin` system scope (app.rls_system); the handler never accepts a
tenant id from the request.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import uuid
from datetime import datetime
from typing import Any, Callable

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.ai_governance_api import is_platform_operator
from app.db import get_db
from app.enterprise_core import _outbox_order_key, append_audit_event, outbox_backlog_stats
from app.models import OutboxEvent, OutboxRequeueEvent, now_utc
from app.api_contracts import decode_time_cursor, encode_time_cursor, validate_idempotency_key
from app.problem import ProblemError, get_correlation_id
from app.rls_system import system_scope

log = logging.getLogger("ai_business_os.outbox_admin")
MAX_PAGE = 100


class RequeueIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=10, max_length=500)

    @field_validator("reason")
    @classmethod
    def _reason(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 10:
            raise ValueError("a reason of at least 10 characters is required")
        return v


_encode_cursor, _decode_cursor = encode_time_cursor, decode_time_cursor   # shared contract: app.api_contracts


def _iso(v: datetime | None) -> str | None:
    return v.isoformat() if v else None


def _item(r: OutboxEvent) -> dict[str, Any]:                  # metadata only: NO payload, NO error text beyond the class name
    return {"event_id": r.id, "organization_id": r.organization_id, "event_type": r.event_type,
            "aggregate_type": r.aggregate_type, "aggregate_id": r.aggregate_id, "attempts": r.attempts,
            "last_error": r.last_error or "", "correlation_id": r.correlation_id, "created_at": _iso(r.created_at),
            "dead_lettered_at": _iso(r.dead_lettered_at), "aggregate_seq": r.aggregate_seq}


def _result(rec: OutboxRequeueEvent, replay: bool) -> dict[str, Any]:
    return {"event_id": rec.outbox_event_id, "organization_id": rec.organization_id, "status": "requeued",
            "previous_attempts": rec.previous_attempts, "requeue_id": rec.id, "idempotent_replay": replay}


def create_outbox_admin_router(current_user: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/v1/platform", tags=["platform-outbox-v1"])

    def _attempt(db: Session, event_id: str, outcome: str) -> int:
        """Requeues of this event so far (applied records), counting this one when it is applied."""
        n = db.execute(select(func.count()).select_from(OutboxRequeueEvent).where(
            OutboxRequeueEvent.outbox_event_id == event_id, OutboxRequeueEvent.outcome == "applied")).scalar() or 0
        return int(n) + (1 if outcome == "requeued" else 0)

    def _tenant_audit(db: Session, row: OutboxEvent, actor_id, outcome: str, reason: str) -> None:
        """Entry in the event's OWN tenant audit chain (same transaction as the requeue): ids, type and seq only, never the payload."""
        append_audit_event(db, row.organization_id, actor_id, f"outbox.requeue.{outcome}", "outbox_event", row.id, {
            "event_id": row.id, "aggregate_type": row.aggregate_type, "aggregate_id": row.aggregate_id,
            "organization_id": row.organization_id, "actor_user_id": actor_id, "occurred_at": now_utc().isoformat(),
            "reason": reason[:500], "attempt_number": _attempt(db, row.id, outcome), "outcome": outcome,
            "original_event": {"id": row.id, "type": row.event_type, "seq": row.seq, "aggregate_seq": row.aggregate_seq}})

    def _record(db: Session, **kw) -> OutboxRequeueEvent:
        rec = OutboxRequeueEvent(correlation_id=(get_correlation_id() or "")[:100], **kw)
        db.add(rec)
        return rec

    @router.get("/outbox/dead-letters")
    def list_dead_letters(limit: int = Query(default=50, ge=1, le=MAX_PAGE), cursor: str | None = Query(default=None, max_length=300),
                          user=Depends(current_user), db: Session = Depends(get_db)):
        if not is_platform_operator(user):
            raise ProblemError(403, "platform_operator_required", "Only a Platform Operator can read dead-lettered outbox events")
        after = _decode_cursor(cursor)
        with system_scope(db, "platform_outbox_admin"):
            q = select(OutboxEvent).where(OutboxEvent.published_at.is_(None), OutboxEvent.dead_lettered_at.is_not(None))
            if after is not None:
                q = q.where(tuple_(OutboxEvent.created_at, OutboxEvent.id) > tuple_(after[0], after[1]))
            rows = db.execute(q.order_by(OutboxEvent.created_at, OutboxEvent.id).limit(limit + 1)).scalars().all()
            stats = outbox_backlog_stats(db)
            page = rows[:limit]
            items = []
            for r in page:
                item = _item(r)             # held_behind: live later events of the same aggregate that wait for this requeue
                item["held_behind"] = db.execute(select(func.count()).select_from(OutboxEvent).where(
                    OutboxEvent.organization_id == r.organization_id, OutboxEvent.aggregate_type == r.aggregate_type,
                    OutboxEvent.aggregate_id == r.aggregate_id, OutboxEvent.published_at.is_(None),
                    OutboxEvent.dead_lettered_at.is_(None), _outbox_order_key(OutboxEvent) > _outbox_order_key(r))).scalar() or 0
                items.append(item)
            nxt = _encode_cursor(page[-1].created_at, page[-1].id) if len(rows) > limit else None
            db.commit()
        return {"items": items, "next_cursor": nxt, "dead_lettered_total": stats["dead_lettered"],
                "held_total": stats["held"]}

    @router.post("/outbox/dead-letters/{event_id}/requeue")
    def requeue(event_id: str, body: RequeueIn, user=Depends(current_user), db: Session = Depends(get_db),
                idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        try:
            canonical = str(uuid.UUID(event_id))
        except ValueError:
            canonical = None
        if not is_platform_operator(user):
            with system_scope(db, "platform_outbox_admin"):
                target = db.execute(select(OutboxEvent).where(OutboxEvent.id == canonical)).scalar_one_or_none() if canonical else None
                if target is not None:                 # target tenant known: the denial is also in THAT tenant's audit chain
                    _tenant_audit(db, target, getattr(user, "id", None), "denied", body.reason)
                _record(db, outbox_event_id=canonical, organization_id=target.organization_id if target is not None else None,
                        actor_user_id=getattr(user, "id", None), actor_role="non_operator", outcome="denied", reason=body.reason[:500])
                db.commit()
            log.warning("outbox requeue denied: user is not a Platform Operator")
            raise ProblemError(403, "platform_operator_required", "Only a Platform Operator can requeue outbox events")
        validate_idempotency_key(idempotency_key)
        if canonical is None:
            raise ProblemError(422, "invalid_event_id", "event_id must be a UUID")
        fingerprint = hashlib.sha256(json.dumps({"event_id": canonical, "reason": body.reason}, sort_keys=True).encode()).hexdigest()

        def stored() -> OutboxRequeueEvent | None:
            rec = db.execute(select(OutboxRequeueEvent).where(
                OutboxRequeueEvent.actor_user_id == user.id, OutboxRequeueEvent.idempotency_key == idempotency_key)).scalar_one_or_none()
            if rec is not None and rec.request_hash != fingerprint:
                raise ProblemError(422, "idempotency_key_reuse", "Idempotency-Key was already used with a different request")
            return rec

        if (rec := stored()) is not None:
            return _result(rec, True)
        with system_scope(db, "platform_outbox_admin"):
            row = db.execute(select(OutboxEvent).where(OutboxEvent.id == canonical).with_for_update()).scalar_one_or_none()
            if row is None:
                db.rollback()
                _record(db, outbox_event_id=canonical, actor_user_id=user.id, actor_role="platform_operator", outcome="failed",
                        reason=body.reason[:500])
                db.commit()
                raise ProblemError(404, "outbox_event_not_found", "Outbox event not found")
            if row.published_at is not None or row.dead_lettered_at is None:
                _tenant_audit(db, row, user.id, "failed", body.reason)
                _record(db, outbox_event_id=row.id, organization_id=row.organization_id, actor_user_id=user.id,
                        actor_role="platform_operator", outcome="failed", reason=body.reason[:500])
                db.commit()
                raise ProblemError(409, "not_dead_lettered", "Only a dead-lettered, unpublished event can be requeued")
            _tenant_audit(db, row, user.id, "requeued", body.reason)
            rec = _record(db, outbox_event_id=row.id, organization_id=row.organization_id, actor_user_id=user.id,
                          actor_role="platform_operator", outcome="applied", reason=body.reason, previous_attempts=row.attempts,
                          previous_last_error=row.last_error, idempotency_key=idempotency_key, request_hash=fingerprint)
            db.execute(update(OutboxEvent).where(OutboxEvent.id == row.id).values(
                dead_lettered_at=None, attempts=0, last_error=None).execution_options(synchronize_session=False))
            try:
                db.commit()
            except IntegrityError:               # a concurrent request with the same key committed first
                db.rollback()
                again = stored()
                if again is None:
                    raise
                return _result(again, True)
            db.refresh(rec)
        log.warning("outbox event %s requeued by a platform operator", canonical)
        return _result(rec, False)

    return router
