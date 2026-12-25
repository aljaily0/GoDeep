"""The first REAL event-handler registry (Phase 7, work package 1), wired into the runnable consumer
(`app.event_consumer_worker`). Handlers follow the EventConsumer contract: `handler(db, envelope)` runs in a TENANT-scoped
session, writes only through `db`, never commits, and performs NO external I/O (the inbox row and the handler's rows commit
together, so a redelivery cannot duplicate the effect).

Registered:
  aurora.approval.requested.v1  ->  one in-app `Notification` per active owner/admin of the organization (same recipient rule as
                                    the synchronous `notify_admin` automation in app/api.py, which is left untouched).
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.event_contracts import Envelope
from app.models import Membership, Notification

CONSUMER_NAME = "inapp-notifications"          # inbox / cursor identity: processed_events.consumer_name
APPROVAL_REQUESTED = "aurora.approval.requested.v1"
NOTIFY_ROLES = ("owner", "admin")


def notify_approval_requested(db: Session, env: Envelope) -> None:
    """In-app notification for the organization's owners/admins (active memberships only: a suspended member is denied every
    resource of the organization, so it is not notified either). The tenant scope of `db` comes from the envelope."""
    recipients = db.execute(select(Membership.user_id).where(
        Membership.company_id == env.organization_id, Membership.role.in_(NOTIFY_ROLES),
        Membership.status == "active").order_by(Membership.user_id)).scalars().all()
    operation = str(env.payload.get("operation", ""))[:120]
    for user_id in recipients:
        db.add(Notification(company_id=env.organization_id, user_id=user_id, title="طلب موافقة جديد",
                            body=f"طلب موافقة جديد على العملية «{operation}» بانتظار القرار."))


HANDLERS = {APPROVAL_REQUESTED: notify_approval_requested}
