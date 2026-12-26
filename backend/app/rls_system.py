"""Explicit, narrow, audited system bypass for PostgreSQL Row-Level Security (migration 0041, see docs/01-architecture/data-architecture/STRICT_RLS.md).

Tenant tables are STRICT: with `app.current_org_id` unset they return no rows and accept no writes. The only
cross-tenant access is the transaction-local flag `app.rls_system = 'on'` which the policies honour. This module is
the ONLY place that sets it:

  * `system_session(reason)`        a fresh session for a named background job (relay, worker, scrape-time gauges).
  * `mark_system(db, reason)`       turns an existing job-owned session into a system session (same flag).
  * `system_scope(db, reason)`      context manager: the flag is on for the block only, then cleared.

`reason` must be one of SYSTEM_REASONS (a fixed allow-list; anything else raises), every use is logged and counted
(`aurora_rls_system_scope_total{reason}`), and no request-derived value ever reaches the flag: request handlers have
no code path to it, only fixed literal reasons from named call sites. The flag is set with `set_config(..., true)`
(transaction-local), re-applied at every transaction start of a marked session by the `after_begin` listener below,
and therefore can never leak to another request through the connection pool.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Callable, Iterator

from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.metrics import RLS_SYSTEM_SCOPES

log = logging.getLogger("ai_business_os.rls_system")

RLS_SYSTEM_SETTING = "app.rls_system"
RLS_USER_SETTING = "app.current_user_id"

# Every legitimate cross-tenant path. Adding a reason is a reviewed code change.
SYSTEM_REASONS = frozenset({
    "outbox_relay",             # publishes every tenant's outbox rows to the stream
    "metrics_gauges",           # scrape-time counts across tenants (outbox backlog, active kill switches)
    "kernel_global_kill",       # the platform-wide kill switch row (scope 'global', tenant_id '')
    "software_worker",          # claims approved runs of any tenant, then works per run
    "engineering_worker",       # Phase 3: finds running engineering analyses of any tenant, then works per tenant
    "platform_outbox_admin",    # Phase 6: platform-operator listing / requeue of dead-lettered outbox events (cross-tenant, audited)
    "software_test_service",    # CLI that records isolated test results for one run id
    "overdue_notifications",    # scheduler scanning every tenant's overdue tasks
    "idempotency_purge",        # TTL cleanup across tenants
    "invitation_token_lookup",  # accept-invitation: find the row by secret token hash before any tenant is known
    "bootstrap",                # first company + owner creation on an empty system
    "system_test",              # tests only
})


_HIGH_FREQUENCY = frozenset({"outbox_relay", "metrics_gauges"})     # counted always, logged at debug only


def _check(reason: str) -> str:
    if reason not in SYSTEM_REASONS:
        raise ValueError(f"unknown RLS system reason: {reason!r}")
    return reason


def _announce(reason: str) -> None:
    RLS_SYSTEM_SCOPES.labels(reason).inc()
    (log.debug if reason in _HIGH_FREQUENCY else log.info)(
        "RLS system scope opened", extra={"event": "rls_system_scope", "reason": reason})


def _set(db: Session, value: str) -> None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT set_config(:k, :v, true)"), {"k": RLS_SYSTEM_SETTING, "v": value})


def mark_system(db: Session, reason: str) -> Session:
    """Make every transaction of `db` a system transaction (job-owned sessions only; never a request session)."""
    db.info["rls_system"] = _check(reason)
    _announce(reason)
    if db.in_transaction():      # a fresh session needs no round trip: the after_begin listener applies it lazily
        _set(db, "on")
    return db


@contextmanager
def system_session(reason: str, factory: Callable[[], Session] | None = None) -> Iterator[Session]:
    if factory is None:
        from app.db import SessionLocal as factory
    db = mark_system(factory(), reason)
    try:
        yield db
    finally:
        db.info.pop("rls_system", None)
        db.close()


@contextmanager
def system_scope(db: Session, reason: str) -> Iterator[Session]:
    """System access on an existing session for the duration of the block only."""
    previous = db.info.get("rls_system")
    mark_system(db, reason)
    try:
        yield db
    finally:
        if previous is None:
            db.info.pop("rls_system", None)
        else:
            db.info["rls_system"] = previous
        try:
            _set(db, previous and "on" or "")
        except Exception:       # transaction already failed/aborted: the flag dies with it
            pass


@event.listens_for(Session, "after_begin")
def _apply_system(session, transaction, connection):
    if session.info.get("rls_system") and connection.dialect.name == "postgresql":
        connection.execute(text("SELECT set_config(:k, 'on', true)"), {"k": RLS_SYSTEM_SETTING})


def set_rls_user(db: Session, user_id: int) -> None:
    """Scope `memberships` visibility to the AUTHENTICATED user's own rows (login, /api/me, company resolution).

    `user_id` must come from verified credentials (token/password check), never from request input. Only the
    memberships policy reads this setting.
    """
    db.info["rls_user_id"] = str(int(user_id))
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT set_config(:k, :v, true)"), {"k": RLS_USER_SETTING, "v": str(int(user_id))})


@event.listens_for(Session, "after_begin")
def _apply_user(session, transaction, connection):
    uid = session.info.get("rls_user_id")
    if uid and connection.dialect.name == "postgresql":
        connection.execute(text("SELECT set_config(:k, :v, true)"), {"k": RLS_USER_SETTING, "v": uid})
