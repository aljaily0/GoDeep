"""PostgreSQL-backed implementations of aurora's persistence ports (increment 4, ADR-0008).

Implements ManifestStore, GrantStore, KillSwitchStore, ToolPinStore and TenantAllowlistStore from
``aurora.ports`` so manifest lifecycle, autonomy grants, kill switches, tool pins and tenant tool allow-lists survive
restarts and are shared by every worker. Only aurora's public ports are imported (aurora never imports backend).

Design:
  * Every operation runs in its own short transaction on a session from ``session_factory`` (no caching, so a kill
    switch flipped by one worker is seen by the next call on any other worker).
  * ManifestStore is optimistic compare-and-swap: ``get`` stamps the record with the row_version it read; ``put``
    updates ``WHERE row_version = <stamp>`` and raises ``StoreConflictError`` if another worker changed the row first
    (the registry does read-modify-write without locks, so a silent last-writer-wins would lose a transition). A put of
    a record that was never read is an INSERT; a duplicate key is also a ``StoreConflictError``. Callers retry.
  * GrantStore upserts under the row lock (INSERT .. ON CONFLICT DO UPDATE, version incremented).
  * ToolPinStore is first-writer-wins (INSERT .. ON CONFLICT DO NOTHING): a pin is never silently rewritten.
  * Tenant-scoped tables (kill switches, allow-lists) carry Row-Level-Security policies (migration 0027). Tenant
    operations set the transaction-local ``app.current_org_id`` to that tenant, so even a buggy caller cannot touch
    another tenant's row when the app role is NOSUPERUSER NOBYPASSRLS. Policies are STRICT since migration 0041: an
    unscoped session sees only the global kill-switch row (read) and writes nothing; the global row is written only
    under the explicit system scope ``kernel_global_kill`` (app.rls_system). Manifests, grants and pins are platform-wide
    (the ports carry no tenant) and therefore have no RLS.
Tables are declared on a private MetaData (not ``Base``) so the legacy create_all()-based migrations never create
them; migration 0027 does.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Callable

from sqlalchemy import (
    Boolean, Column, DateTime, Integer, MetaData, String, Table, Text, func, select, text, update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from aurora.agent_contract import AgentManifest, AgentState, AutonomyLevel
from aurora.ports import AutonomyGrant, ManifestRecord
from aurora.workflow import HistoryConflict, HistoryEvent

from app.models import KernelConsumedDecision, WorkflowActivityResult, WorkflowHistoryEvent

metadata = MetaData()
GLOBAL_SCOPE, TENANT_SCOPE = "global", "tenant"

kernel_manifests = Table(
    "kernel_manifests", metadata,
    Column("agent_id", String(200), primary_key=True), Column("agent_version", String(80), primary_key=True),
    Column("manifest_json", Text, nullable=False), Column("state", String(20), nullable=False),
    Column("registered_by", String(200), nullable=False), Column("approved_digest", String(200), nullable=True),
    Column("history_json", Text, nullable=False, server_default="[]"),
    Column("row_version", Integer, nullable=False, server_default="1"),
    Column("updated_at", DateTime(timezone=True), nullable=False))
kernel_autonomy_grants = Table(
    "kernel_autonomy_grants", metadata,
    Column("agent_id", String(200), primary_key=True), Column("agent_version", String(80), primary_key=True),
    Column("level", String(10), nullable=False), Column("granted_by", String(200), nullable=False),
    Column("granted_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=True),
    Column("revoked_at", DateTime(timezone=True), nullable=True),
    Column("revoked_by", String(200), nullable=True), Column("revoke_reason", Text, nullable=False, server_default=""),
    Column("row_version", Integer, nullable=False, server_default="1"))
kernel_kill_switches = Table(
    "kernel_kill_switches", metadata,
    Column("scope", String(10), primary_key=True), Column("tenant_id", String(100), primary_key=True),  # '' = global
    Column("active", Boolean, nullable=False), Column("updated_at", DateTime(timezone=True), nullable=False))
kernel_tool_pins = Table(
    "kernel_tool_pins", metadata,
    Column("tool_name", String(200), primary_key=True), Column("definition_hash", String(200), nullable=False),
    Column("pinned_at", DateTime(timezone=True), nullable=False))
kernel_tenant_allowlists = Table(
    "kernel_tenant_allowlists", metadata,
    Column("tenant_id", String(100), primary_key=True), Column("tools_json", Text, nullable=False),
    Column("row_version", Integer, nullable=False, server_default="1"),
    Column("updated_at", DateTime(timezone=True), nullable=False))

KERNEL_TABLES = (kernel_manifests, kernel_autonomy_grants, kernel_kill_switches, kernel_tool_pins,
                 kernel_tenant_allowlists)


class StoreConflictError(RuntimeError):
    """A concurrent writer changed (or created) the row first; re-read and retry the operation."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    """SQLite drops tzinfo; every value we store is UTC, so restore it (a naive value would fail closed)."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _insert(session: Session, table: Table):
    if session.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert(table)


class _Base:
    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._factory = session_factory

    def _tx(self, tenant_id: str | None = None, system: str | None = None):
        """A session already inside a transaction; `tenant_id` scopes it to that tenant for RLS (PostgreSQL).
        `system` (a fixed reason from app.rls_system) is only for the platform-wide global kill-switch row."""
        s = self._factory()
        s.begin()
        if system is not None:
            from app.rls_system import mark_system
            mark_system(s, system)
        if tenant_id is not None and s.get_bind().dialect.name == "postgresql":
            s.execute(text("SELECT set_config('app.current_org_id', :t, true)"), {"t": str(tenant_id)})
        return _Tx(s)


class _Tx:
    def __init__(self, s: Session) -> None:
        self.s = s

    def __enter__(self) -> Session:
        return self.s

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if exc_type is None:
                self.s.commit()
            else:
                self.s.rollback()
        finally:
            self.s.close()


# --- manifests (optimistic CAS) ----------------------------------------------------------------------------------
class PgManifestStore(_Base):
    def get(self, agent_id: str, version: str) -> ManifestRecord | None:
        t = kernel_manifests
        with self._tx() as s:
            row = s.execute(select(t).where(t.c.agent_id == agent_id, t.c.agent_version == version)).first()
        if row is None:
            return None
        rec = ManifestRecord(
            manifest=AgentManifest.model_validate_json(row.manifest_json), state=AgentState(row.state),
            registered_by=row.registered_by, approved_digest=row.approved_digest,
            history=[(AgentState(st), who) for st, who in json.loads(row.history_json)])
        rec._db_version = row.row_version          # type: ignore[attr-defined]  (CAS stamp)
        return rec

    def put(self, agent_id: str, version: str, record: ManifestRecord) -> None:
        t = kernel_manifests
        values = dict(manifest_json=record.manifest.model_dump_json(), state=str(record.state.value),
                      registered_by=record.registered_by, approved_digest=record.approved_digest,
                      history_json=json.dumps([[str(st.value), who] for st, who in record.history]),
                      updated_at=_now())
        stamp = getattr(record, "_db_version", None)
        try:
            with self._tx() as s:
                if stamp is None:
                    s.execute(t.insert().values(agent_id=agent_id, agent_version=version, row_version=1, **values))
                    record._db_version = 1          # type: ignore[attr-defined]
                else:
                    res = s.execute(update(t).where(t.c.agent_id == agent_id, t.c.agent_version == version,
                                                    t.c.row_version == stamp)
                                    .values(row_version=stamp + 1, **values))
                    if res.rowcount != 1:
                        raise StoreConflictError(f"manifest {agent_id}@{version} was changed concurrently")
                    record._db_version = stamp + 1  # type: ignore[attr-defined]
        except IntegrityError as exc:
            raise StoreConflictError(f"manifest {agent_id}@{version} already exists") from exc

    def keys(self) -> tuple[tuple[str, str], ...]:
        t = kernel_manifests
        with self._tx() as s:
            return tuple((r[0], r[1]) for r in s.execute(select(t.c.agent_id, t.c.agent_version)))


# --- grants ------------------------------------------------------------------------------------------------------
class PgGrantStore(_Base):
    def get(self, agent_id: str, version: str) -> AutonomyGrant | None:
        t = kernel_autonomy_grants
        with self._tx() as s:
            r = s.execute(select(t).where(t.c.agent_id == agent_id, t.c.agent_version == version)).first()
        if r is None:
            return None
        return AutonomyGrant(r.agent_id, r.agent_version, AutonomyLevel(r.level), r.granted_by,
                             granted_at=_aware(r.granted_at), expires_at=_aware(r.expires_at),
                             revoked_at=_aware(r.revoked_at), revoked_by=r.revoked_by,
                             revoke_reason=r.revoke_reason or "")

    def put(self, grant: AutonomyGrant) -> None:
        t = kernel_autonomy_grants
        vals = dict(level=str(grant.level.value), granted_by=grant.granted_by, granted_at=grant.granted_at,
                    expires_at=grant.expires_at, revoked_at=grant.revoked_at, revoked_by=grant.revoked_by,
                    revoke_reason=grant.revoke_reason)
        with self._tx() as s:
            ins = _insert(s, t).values(agent_id=grant.agent_id, agent_version=grant.version, row_version=1, **vals)
            s.execute(ins.on_conflict_do_update(index_elements=[t.c.agent_id, t.c.agent_version],
                                                set_={**vals, "row_version": t.c.row_version + 1}))


# --- kill switches -----------------------------------------------------------------------------------------------
class PgKillSwitchStore(_Base):
    def _get(self, scope: str, tenant_id: str, scoped: str | None) -> bool:
        t = kernel_kill_switches
        with self._tx(scoped) as s:
            v = s.execute(select(t.c.active).where(t.c.scope == scope, t.c.tenant_id == tenant_id)).scalar()
        return bool(v)

    def _set(self, scope: str, tenant_id: str, scoped: str | None, on: bool) -> None:
        t = kernel_kill_switches
        # the global row (tenant_id '') belongs to no tenant: writing it is an explicit system operation
        with self._tx(scoped, system="kernel_global_kill" if scoped is None else None) as s:
            ins = _insert(s, t).values(scope=scope, tenant_id=tenant_id, active=bool(on), updated_at=_now())
            s.execute(ins.on_conflict_do_update(index_elements=[t.c.scope, t.c.tenant_id],
                                                set_={"active": bool(on), "updated_at": _now()}))

    def is_global(self) -> bool:
        return self._get(GLOBAL_SCOPE, "", None)

    def set_global(self, on: bool) -> None:
        self._set(GLOBAL_SCOPE, "", None, on)

    def is_tenant(self, tenant_id: str) -> bool:
        return self._get(TENANT_SCOPE, str(tenant_id), str(tenant_id))

    def set_tenant(self, tenant_id: str, on: bool) -> None:
        self._set(TENANT_SCOPE, str(tenant_id), str(tenant_id), on)


# Same rows as PgKillSwitchStore, but on a CALLER-OWNED session so the state change commits in the same transaction
# as its audit and outbox events (admin API). The session must already be RLS-scoped to `tenant_id`.
def read_tenant_kill(session: Session, tenant_id: str) -> bool:
    t = kernel_kill_switches
    return bool(session.execute(select(t.c.active).where(t.c.scope == TENANT_SCOPE,
                                                         t.c.tenant_id == str(tenant_id))).scalar())


def read_global_kill(session: Session) -> bool:
    t = kernel_kill_switches
    return bool(session.execute(select(t.c.active).where(t.c.scope == GLOBAL_SCOPE, t.c.tenant_id == "")).scalar())


def write_tenant_kill(session: Session, tenant_id: str, on: bool) -> bool:
    """Set the tenant switch on `session` (caller commits); returns the TRUE previous state (V6-14).

    Ensures the row exists (INSERT .. ON CONFLICT DO NOTHING, an absent row means off), then locks it with
    SELECT .. FOR UPDATE before reading, so concurrent PUTs serialise on the row and each sees the state the
    previous one committed. SQLite has no row locks (single writer): the FOR UPDATE is a no-op there."""
    t = kernel_kill_switches
    tid = str(tenant_id)
    session.execute(_insert(session, t).values(scope=TENANT_SCOPE, tenant_id=tid, active=False, updated_at=_now())
                    .on_conflict_do_nothing(index_elements=[t.c.scope, t.c.tenant_id]))
    previous = bool(session.execute(select(t.c.active).where(t.c.scope == TENANT_SCOPE, t.c.tenant_id == tid)
                                    .with_for_update()).scalar())
    session.execute(update(t).where(t.c.scope == TENANT_SCOPE, t.c.tenant_id == tid)
                    .values(active=bool(on), updated_at=_now()))
    return previous


# --- tool pins (first writer wins) -------------------------------------------------------------------------------
class PgToolPinStore(_Base):
    def get(self, tool_name: str) -> str | None:
        t = kernel_tool_pins
        with self._tx() as s:
            return s.execute(select(t.c.definition_hash).where(t.c.tool_name == tool_name)).scalar()

    def put(self, tool_name: str, definition_hash: str) -> None:
        t = kernel_tool_pins
        with self._tx() as s:
            s.execute(_insert(s, t).values(tool_name=tool_name, definition_hash=definition_hash, pinned_at=_now())
                      .on_conflict_do_nothing(index_elements=[t.c.tool_name]))


# --- tenant allow-lists ------------------------------------------------------------------------------------------
class PgTenantAllowlistStore(_Base):
    def get(self, tenant_id: str) -> frozenset[str] | None:
        t = kernel_tenant_allowlists
        with self._tx(str(tenant_id)) as s:
            raw = s.execute(select(t.c.tools_json).where(t.c.tenant_id == str(tenant_id))).scalar()
        return None if raw is None else frozenset(json.loads(raw))

    def put(self, tenant_id: str, tools: frozenset[str]) -> None:
        t = kernel_tenant_allowlists
        vals = dict(tools_json=json.dumps(sorted(tools)), updated_at=_now())
        with self._tx(str(tenant_id)) as s:
            ins = _insert(s, t).values(tenant_id=str(tenant_id), row_version=1, **vals)
            s.execute(ins.on_conflict_do_update(index_elements=[t.c.tenant_id],
                                                set_={**vals, "row_version": t.c.row_version + 1}))


# --- single-use decision ledger (migration 0042) -----------------------------------------------------------------
class PgDecisionLedgerStore(_Base):
    """aurora ``DecisionLedgerStore`` on ``kernel_consumed_decisions`` (platform-wide, no RLS: the port has no tenant and
    the ids are unguessable digests). ``consume`` is one INSERT .. ON CONFLICT DO NOTHING; True iff a row was inserted.
    An expired (or naive / malformed) ``expires_at`` is refused before any write. Storage errors propagate (fail closed:
    ``trust.py`` treats any exception as "not consumable")."""

    def consume(self, decision_id: str, expires_at: datetime | None = None) -> bool:
        if not isinstance(decision_id, str) or not decision_id:
            return False
        if expires_at is not None and (not isinstance(expires_at, datetime) or expires_at.tzinfo is None
                                       or _now() >= expires_at):
            return False
        t = KernelConsumedDecision.__table__
        with self._tx() as s:
            # RETURNING, not rowcount: psycopg reports -1 for INSERT .. ON CONFLICT DO NOTHING through SQLAlchemy
            res = s.execute(_insert(s, t).values(decision_id=decision_id, expires_at=expires_at, consumed_at=_now())
                            .on_conflict_do_nothing(index_elements=[t.c.decision_id]).returning(t.c.decision_id))
            return res.first() is not None

    def prune(self, now: datetime | None = None) -> int:
        t = KernelConsumedDecision.__table__
        at = now if now is not None else _now()
        with self._tx() as s:
            return int(s.execute(t.delete().where(t.c.expires_at.is_not(None), t.c.expires_at <= at)).rowcount or 0)


# --- workflow history (migration 0042) ---------------------------------------------------------------------------
def _canon(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class PgWorkflowHistoryStore(_Base):
    """aurora ``WorkflowHistoryStore`` for ONE tenant on ``workflow_history_events`` / ``workflow_activity_results``.
    Append-only (the database rejects UPDATE/DELETE); every operation runs in a transaction scoped to the tenant, so RLS
    (``tenant_id = app.current_org_id``) and the explicit tenant filter both apply. ``append`` is optimistic: it inserts
    iff the log holds exactly ``expected_len`` events, and a lost race (primary key conflict) is a ``HistoryConflict``."""

    def __init__(self, session_factory: Callable[[], Session], tenant_id: str) -> None:
        super().__init__(session_factory)
        if not str(tenant_id):
            raise ValueError("tenant_id is required")
        self._tenant = str(tenant_id)

    def append(self, instance_id: str, expected_len: int, event: HistoryEvent) -> None:
        if event.instance_id != instance_id or event.seq != expected_len:
            raise HistoryConflict(f"{instance_id}: expected length {expected_len}, event seq {event.seq}")
        t = WorkflowHistoryEvent.__table__
        try:
            with self._tx(self._tenant) as s:
                found = s.execute(select(func.count()).select_from(t).where(
                    t.c.tenant_id == self._tenant, t.c.instance_id == instance_id)).scalar() or 0
                if found != expected_len:
                    raise HistoryConflict(f"{instance_id}: expected length {expected_len}, found {found}")
                s.execute(t.insert().values(tenant_id=self._tenant, instance_id=instance_id, seq=event.seq,
                                            type=event.type, data=_canon(event.data), ts=event.ts,
                                            prev_hash=event.prev_hash, hash=event.hash))
        except IntegrityError as exc:
            raise HistoryConflict(f"{instance_id}: concurrent append at seq {event.seq}") from exc

    def read(self, instance_id: str) -> tuple[HistoryEvent, ...]:
        t = WorkflowHistoryEvent.__table__
        with self._tx(self._tenant) as s:
            rows = s.execute(select(t).where(t.c.tenant_id == self._tenant, t.c.instance_id == instance_id)
                             .order_by(t.c.seq)).all()
        return tuple(HistoryEvent(r.instance_id, r.seq, r.type, json.loads(r.data), r.ts, r.prev_hash, r.hash)
                     for r in rows)

    def put_activity_result(self, key: str, result: dict) -> dict:
        t = WorkflowActivityResult.__table__
        with self._tx(self._tenant) as s:
            s.execute(_insert(s, t).values(tenant_id=self._tenant, key=key, result=_canon(result))
                      .on_conflict_do_nothing(index_elements=[t.c.tenant_id, t.c.key]))
            stored = s.execute(select(t.c.result).where(t.c.tenant_id == self._tenant, t.c.key == key)).scalar()
        return json.loads(stored)

    def get_activity_result(self, key: str) -> dict | None:
        t = WorkflowActivityResult.__table__
        with self._tx(self._tenant) as s:
            stored = s.execute(select(t.c.result).where(t.c.tenant_id == self._tenant, t.c.key == key)).scalar()
        return None if stored is None else json.loads(stored)


class KernelStores:
    """The five ports on one session factory (pass to AgentKernel / ManifestRegistry / ToolGateway)."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self.manifests = PgManifestStore(session_factory)
        self.grants = PgGrantStore(session_factory)
        self.kill_switches = PgKillSwitchStore(session_factory)
        self.pins = PgToolPinStore(session_factory)
        self.allowlists = PgTenantAllowlistStore(session_factory)
