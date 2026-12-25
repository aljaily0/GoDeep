"""Enterprise core services: tenant context, hash-chained audit, outbox, idempotency, cursors."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import Depends, Request
from sqlalchemy import delete, event, exists, func, select, text, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from app.audit_keys import HASH_ALG_HMAC, HASH_ALG_LEGACY, get_keyring, hmac_hex
from app.db import get_db
from app.iam import authorize
from app.models import (
    Company, EnterpriseApproval, EnterpriseAuditEvent, EnterpriseAuditHead, EnterpriseAuditKeyBoundary,
    IdempotencyRecord, Membership,
    OutboxEvent, User, now_utc,
)
from app.metrics import (OUTBOX_DEAD_LETTERED, OUTBOX_HELD, OUTBOX_PUBLISH_FAILURES, OUTBOX_PUBLISHED,
                         record_rls_check)
from app.problem import ProblemError, get_correlation_id

GENESIS_HASH = "0" * 64
MAX_CURSOR_VALUE = 2**31 - 1  # offsets/ids beyond this (or negative) break PostgreSQL; reject as 400
CURRENT_POLICY_VERSION = "iam.v1"


# --- tenant context -----------------------------------------------------------
@dataclass(frozen=True)
class TenantContext:
    organization_id: int
    user: User
    role: str
    db: Session

    def require(self, permission: str, resource_organization_id: int | None = None) -> None:
        """RBAC check via app.iam.authorize; resource_organization_id is the ABAC hook."""
        decision = authorize(
            role=self.role, permission=permission,
            membership_company_id=self.organization_id, requested_company_id=self.organization_id,
            resource_company_id=resource_organization_id,
        )
        if not decision.allowed:
            raise ProblemError(403, "permission_denied", f"Missing permission: {permission}")

    def require_audited(self, permission: str, detail: str, details: dict | None = None) -> None:
        """Handler-internal permission check (increment 10): like `require`, but a denial is appended to the tenant
        hash chain as `authz.deny` (and committed) and raised as 403 with the caller's legacy `detail` string."""
        decision = authorize(
            role=self.role, permission=permission,
            membership_company_id=self.organization_id, requested_company_id=self.organization_id)
        if decision.allowed:
            return
        append_audit_event(
            self.db, self.organization_id, self.user.id, "authz.deny", "permission", permission,
            {"permission": permission, "reason": decision.reason, "role": self.role, "scope": "handler", **(details or {})})
        self.db.commit()
        raise ProblemError(403, "permission_denied", detail)


READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
RLS_SETTING = "app.current_org_id"


def set_rls_org(db: Session, organization_id: int) -> None:
    """Scope this session to one organization for PostgreSQL RLS (see migration 0024).

    The setting is transaction-local (set_config(..., true)), so it is re-applied at every transaction start
    through the after_begin listener below; no value can leak to another request via the connection pool.
    """
    db.info["rls_org_id"] = str(organization_id)
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT set_config(:k, :v, true)"), {"k": RLS_SETTING, "v": str(organization_id)})


@event.listens_for(Session, "after_begin")
def _apply_rls_org(session, transaction, connection):
    org = session.info.get("rls_org_id")
    if org and connection.dialect.name == "postgresql":
        connection.execute(text("SELECT set_config(:k, :v, true)"), {"k": RLS_SETTING, "v": org})


def resolve_tenant(db: Session, organization_id: int, user: User,
                   not_found_detail: str = "Organization not found",
                   suspended_detail: str = "Membership suspended") -> TenantContext:
    """Non-members get 404 (existence of other tenants is not disclosed).

    Increment 10d: a member SUSPENDED in this organization gets 403 (fail closed: anything other than status 'active' is
    denied) and the denial is chained as `authz.deny`; the user's memberships in other organizations are unaffected.
    """
    membership = db.query(Membership).filter_by(company_id=organization_id, user_id=user.id).first()
    if membership is None or db.get(Company, organization_id) is None:
        raise ProblemError(404, "organization_not_found", not_found_detail)
    set_rls_org(db, organization_id)
    if membership.status != "active":
        append_audit_event(db, organization_id, user.id, "authz.deny", "membership", user.id,
                           {"reason": "membership_suspended", "role": membership.role})
        db.commit()
        raise ProblemError(403, "membership_suspended", suspended_detail)
    return TenantContext(organization_id, user, membership.role, db)


def build_tenant_dependencies(current_user):
    """Return (tenant, require_permission) FastAPI dependency factories bound to the app's auth dependency.

    require_permission(p) resolves the tenant (non-member -> 404, not audited: outsiders must not be able to write
    into another organization's chain), evaluates app.iam.authorize, appends an `authz.allow` / `authz.deny`
    event to the hash-chained audit and commits it, then returns the TenantContext or raises 403.
    """
    def tenant(organization_id: int, user=Depends(current_user), db: Session = Depends(get_db)) -> TenantContext:
        return resolve_tenant(db, organization_id, user)

    def require_permission(permission: str):
        def dependency(request: Request, ctx: TenantContext = Depends(tenant)) -> TenantContext:
            decision = authorize(
                role=ctx.role, permission=permission, membership_company_id=ctx.organization_id,
                requested_company_id=ctx.organization_id)
            # Allowed READS are not chained (I2B-4/B8: polling must not grow the chain or take the org lock);
            # every denial and every allowed write/state-changing request is.
            if not decision.allowed or request.method not in READ_METHODS:
                append_audit_event(
                    ctx.db, ctx.organization_id, ctx.user.id, "authz.allow" if decision.allowed else "authz.deny",
                    "permission", permission,
                    {"permission": permission, "reason": decision.reason, "role": ctx.role,
                     "method": request.method, "path": request.url.path})
                ctx.db.commit()
            if not decision.allowed:
                raise ProblemError(403, "permission_denied", f"Missing permission: {permission}")
            return ctx
        return dependency

    return tenant, require_permission


def build_company_permission(current_user, *, not_found_detail: str, denied_detail: str):
    """Permission dependency for LEGACY `/api/companies/{company_id}/...` paths (increment 7).

    Same engine as `build_tenant_dependencies` (membership -> 404, `app.iam.authorize`, `authz.allow`/`authz.deny`
    audit chain event for denials and writes, RLS org context via `set_rls_org`), but bound to the legacy
    `company_id` path parameter and returning the legacy Arabic `detail` strings so existing clients see the same
    status codes and error bodies. Returns `require_permission(permission) -> dependency`.
    """
    def tenant(company_id: int, user=Depends(current_user), db: Session = Depends(get_db)) -> TenantContext:
        return resolve_tenant(db, company_id, user, not_found_detail=not_found_detail, suspended_detail=denied_detail)

    def require_permission(permission: str):
        def dependency(request: Request, ctx: TenantContext = Depends(tenant)) -> TenantContext:
            decision = authorize(
                role=ctx.role, permission=permission, membership_company_id=ctx.organization_id,
                requested_company_id=ctx.organization_id)
            if not decision.allowed or request.method not in READ_METHODS:
                append_audit_event(
                    ctx.db, ctx.organization_id, ctx.user.id, "authz.allow" if decision.allowed else "authz.deny",
                    "permission", permission,
                    {"permission": permission, "reason": decision.reason, "role": ctx.role,
                     "method": request.method, "path": request.url.path})
                ctx.db.commit()
            if not decision.allowed:
                raise ProblemError(403, "permission_denied", denied_detail)
            return ctx
        return dependency

    return require_permission


# --- audit chain --------------------------------------------------------------
def _ts(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _canonical(e: EnterpriseAuditEvent, keyed_key_id: str | None = None) -> str:
    body = {
        "id": e.id, "organization_id": e.organization_id, "seq": e.seq, "actor_user_id": e.actor_user_id,
        "action": e.action, "target_type": e.target_type, "target_id": e.target_id, "details": e.details,
        "correlation_id": e.correlation_id, "occurred_at": _ts(e.occurred_at), "prev_hash": e.prev_hash,
    }
    if keyed_key_id is not None:   # algorithm and key id are authenticated, so they cannot be swapped silently
        body["hash_alg"], body["hash_key_id"] = HASH_ALG_HMAC, keyed_key_id
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_event_hash(e: EnterpriseAuditEvent) -> str:
    """LEGACY unkeyed SHA-256 (rows with hash_alg NULL). Unchanged so existing chains keep verifying."""
    return hashlib.sha256(_canonical(e).encode("utf-8")).hexdigest()


def compute_event_hash_keyed(e: EnterpriseAuditEvent, key_id: str, key: bytes) -> str:
    return hmac_hex(key, _canonical(e, key_id).encode("utf-8"))


def _load_head(db: Session, organization_id: int):
    # populate_existing: with expire_on_commit=False the identity map may hold a stale head.
    return db.execute(select(EnterpriseAuditHead).where(EnterpriseAuditHead.organization_id == organization_id)
                      .execution_options(populate_existing=True)).scalar_one_or_none()


def _head_canonical(organization_id: int, seq: int, event_hash: str, key_id: str, keyed_since_seq: int | None) -> bytes:
    body = {"kind": "audit-head", "v": 1, "organization_id": organization_id, "seq": seq, "event_hash": event_hash,
            "hash_key_id": key_id, "keyed_since_seq": keyed_since_seq}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compute_head_mac(organization_id: int, seq: int, event_hash: str, key_id: str, key: bytes,
                     keyed_since_seq: int | None) -> str:
    return hmac_hex(key, _head_canonical(organization_id, seq, event_hash, key_id, keyed_since_seq))


def seal_head(head: EnterpriseAuditHead, key_id: str, key: bytes, keyed_since_seq: int | None) -> None:
    """Set the keyed seal fields on `head` for its CURRENT seq/event_hash (caller flushes)."""
    head.head_key_id, head.keyed_since_seq = key_id, keyed_since_seq
    head.head_mac = compute_head_mac(head.organization_id, head.seq, head.event_hash, key_id, key, keyed_since_seq)


def _boundary_canonical(organization_id: int, key_id: str, from_seq: int) -> bytes:
    body = {"kind": "audit-key-boundary", "v": 1, "organization_id": organization_id, "key_id": key_id,
            "from_seq": from_seq}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compute_boundary_mac(organization_id: int, key_id: str, key: bytes, from_seq: int) -> str:
    return hmac_hex(key, _boundary_canonical(organization_id, key_id, from_seq))


def record_key_boundary(db: Session, organization_id: int, key_id: str, key: bytes, from_seq: int) -> bool:
    """Persist (once) the seq at which `key_id` first signs this organization's chain (V6-13). Returns True if written.
    The MAC is made with that key itself, so a holder of only an older key can neither forge nor move it."""
    if db.get(EnterpriseAuditKeyBoundary, (organization_id, key_id)) is not None:
        return False
    db.add(EnterpriseAuditKeyBoundary(organization_id=organization_id, key_id=key_id, from_seq=from_seq,
                                      mac=compute_boundary_mac(organization_id, key_id, key, from_seq),
                                      created_at=now_utc()))
    return True


def append_audit_event(db: Session, organization_id: int, actor_user_id: int | None, action: str,
                       target_type: str, target_id, details: dict | None = None) -> EnterpriseAuditEvent:
    """Append to the org chain inside the caller's transaction (caller commits)."""
    # Serialize chain heads per organization on PostgreSQL (no-op on SQLite). key_share=True renders
    # FOR NO KEY UPDATE: still self-conflicting (serialises writers) but NOT blocked by the FOR KEY SHARE lock that
    # every FK insert (e.g. an approval row) holds on the company row, which with FOR UPDATE could deadlock.
    db.execute(select(Company.id).where(Company.id == organization_id).with_for_update(key_share=True))
    last = db.execute(
        select(EnterpriseAuditEvent).where(EnterpriseAuditEvent.organization_id == organization_id)
        .order_by(EnterpriseAuditEvent.seq.desc()).limit(1)
    ).scalar_one_or_none()
    row = EnterpriseAuditEvent(
        id=str(uuid.uuid4()), organization_id=organization_id, seq=(last.seq + 1) if last else 1,
        actor_user_id=actor_user_id, action=action, target_type=target_type, target_id=str(target_id),
        details=json.dumps(details or {}, sort_keys=True, ensure_ascii=False, default=str),
        correlation_id=get_correlation_id(), occurred_at=now_utc(),
        prev_hash=last.event_hash if last else GENESIS_HASH, event_hash="",
    )
    current = get_keyring().current()
    if current is None:
        row.event_hash = compute_event_hash(row)             # no key configured: legacy unkeyed (non-production only)
    else:
        row.hash_alg, row.hash_key_id = HASH_ALG_HMAC, current[0]
        row.event_hash = compute_event_hash_keyed(row, current[0], current[1])
    db.add(row)
    head = _load_head(db, organization_id)
    if current is not None and (head is None or head.head_key_id != current[0]
                                or (head.keyed_since_seq or 0) > head.seq):
        record_key_boundary(db, organization_id, current[0], current[1], row.seq)    # first use of this key (V6-13)
    if head is None:
        head = EnterpriseAuditHead(organization_id=organization_id, seq=row.seq, event_hash=row.event_hash,
                                   updated_at=now_utc())
        db.add(head)
    else:
        head.seq, head.event_hash, head.updated_at = row.seq, row.event_hash, now_utc()
    if current is not None:
        # keyed floor (V6-01): set once, at the first keyed append; carried by every later seal
        seal_head(head, current[0], current[1], head.keyed_since_seq or row.seq)
    db.flush()
    return row


_HEX64 = re.compile(r"[0-9a-f]{64}")


def _is_hex64(value) -> bool:
    return isinstance(value, str) and _HEX64.fullmatch(value) is not None


def _eq(a: str, b: str) -> bool:
    """Constant-time comparison of two hex strings that never raises (non-ASCII / NULL are simply unequal)."""
    try:
        return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
    except (AttributeError, UnicodeError):
        return False


def audit_key_boundaries_required() -> bool:
    from app.config import settings
    flag = getattr(settings, "audit_require_key_boundaries", None)
    return is_strict_environment(settings.environment) if flag is None else bool(flag)


def audit_sealing_required() -> bool:
    from app.config import settings
    flag = getattr(settings, "audit_require_sealed_heads", None)
    return is_strict_environment(settings.environment) if flag is None else bool(flag)


def verify_audit_chain(db: Session, organization_id: int, *, require_sealed: bool | None = None,
                       require_boundaries: bool | None = None) -> dict:
    """Recompute the chain (streamed, constant memory) and compare its tail with the separately stored, keyed head.

    Mixed chains: rows with hash_alg NULL are legacy unkeyed SHA-256; rows with 'hmac-sha256' are verified with the
    key named by hash_key_id from the key ring (AUDIT_HMAC_KEY / AUDIT_HMAC_PREVIOUS_KEYS). Fail closed reasons:
    'key_unavailable' / 'unknown_algorithm' (unknown key id / algorithm), 'downgrade' (a legacy row after a keyed row, or
    at/after the head's keyed_since_seq floor), 'key_regression' (an older key signing after a newer one),
    'malformed_hash' (non-hex hash data), 'head_mac_invalid' (the head seal does not verify), 'head_unsealed' (no seal
    where one is required: `require_sealed`, default = strict environments / AUDIT_REQUIRE_SEALED_HEADS),
    'head_mismatch' (tail truncated, or events beyond the head), 'boundary_invalid' / 'boundary_mismatch' /
    'boundary_beyond_head' / 'boundary_missing' (recorded key rotation boundaries, V6-13; `require_boundaries`, default =
    strict environments / AUDIT_REQUIRE_KEY_BOUNDARIES, only controls 'boundary_missing').
    Result: valid, checked, first_invalid_seq, optional reason/key_id, `sealed`, `keyed_since_seq`, `last_seq`,
    `last_hash`, and `segments` (runs sharing an algorithm + key id: alg, key_id, from_seq, to_seq, count).

    The head is read FIRST and only events up to head.seq are streamed, so appends committed during verification
    cannot cause a false mismatch (V6-12); a head that moved meanwhile is re-read (bounded retries).

    Detects edits, reordering, middle deletions and, once the head is sealed, tail truncation + head rewrite and
    downgrade of the whole chain to legacy rows by an attacker WITHOUT the key. NOT detectable without an external
    anchor: deleting every event AND the head of an org, or restoring an older (event, head) pair together (rollback).
    See docs/02-roadmap/increments/backend/AUDIT_INTEGRITY_INCREMENT_6.md and docs/03-validation/increment-reviews/REVIEW_4_6_FIXES_BACKEND.md.
    """
    if require_sealed is None:
        require_sealed = audit_sealing_required()
    if require_boundaries is None:
        require_boundaries = audit_key_boundaries_required()
    res: dict = {}
    for _ in range(3):
        res = _verify_chain_once(db, organization_id, require_sealed, require_boundaries)
        if not res.pop("_retry", False):
            break
    res.pop("_retry", None)
    return res


def _verify_chain_once(db: Session, organization_id: int, require_sealed: bool, require_boundaries: bool = False) -> dict:
    try:
        ring = get_keyring()
    except ValueError:          # AuditKeyConfigError: cannot trust any keyed row
        ring = None
    head = _load_head(db, organization_id)
    sealed = bool(head is not None and (head.head_mac is not None or head.head_key_id is not None))
    floor = None
    segments: list[dict] = []
    checked = 0
    prev, expected_seq = GENESIS_HASH, 1

    def result(valid, row_seq=None, reason=None, **extra):
        out = {"valid": valid, "checked": checked, "first_invalid_seq": row_seq, "segments": segments,
               "sealed": sealed, "keyed_since_seq": floor, "last_seq": checked, "last_hash": prev}
        if reason:
            out["reason"] = reason
        out.update(extra)
        return out

    head_problem = None         # reported AFTER the rows so the more precise per-row failure wins
    if sealed:
        key = None if ring is None or not head.head_key_id else ring.get(head.head_key_id)
        if key is None:
            head_problem = ("key_unavailable", {"key_id": head.head_key_id})
        elif not _is_hex64(head.head_mac) or not _is_hex64(head.event_hash) or not _eq(
                head.head_mac, compute_head_mac(organization_id, head.seq, head.event_hash, head.head_key_id, key,
                                                head.keyed_since_seq)):
            head_problem = ("head_mac_invalid", {})
        else:
            floor = head.keyed_since_seq if head.keyed_since_seq is not None else 1
    elif head is not None and require_sealed:
        head_problem = ("head_unsealed", {})
    q = select(EnterpriseAuditEvent).where(EnterpriseAuditEvent.organization_id == organization_id)
    if head is not None:
        q = q.where(EnterpriseAuditEvent.seq <= head.seq)
    stream = db.execute(q.order_by(EnterpriseAuditEvent.seq).execution_options(yield_per=500))
    seen_keyed, last_key_id, retired = False, None, set()
    first_seq: dict = {}        # key id -> seq of its first row in this chain (compared with the recorded boundaries)
    for (row,) in stream:
        if row.seq != expected_seq or row.prev_hash != prev:
            return result(False, row.seq)
        if row.hash_alg is None and row.hash_key_id is None:
            alg, key_id, expected = HASH_ALG_LEGACY, None, compute_event_hash(row)
            if seen_keyed or (floor is not None and row.seq >= floor):
                return result(False, row.seq, "downgrade")
        elif row.hash_alg == HASH_ALG_HMAC and row.hash_key_id:
            alg, key_id, seen_keyed = HASH_ALG_HMAC, row.hash_key_id, True
            first_seq.setdefault(key_id, row.seq)
            if key_id != last_key_id:
                if key_id in retired:       # V6-13: a key that was replaced must not sign later events
                    return result(False, row.seq, "key_regression", key_id=key_id)
                if last_key_id is not None:
                    retired.add(last_key_id)
                last_key_id = key_id
            key = None if ring is None else ring.get(row.hash_key_id)
            if key is None:
                return result(False, row.seq, "key_unavailable", key_id=row.hash_key_id)
            expected = compute_event_hash_keyed(row, row.hash_key_id, key)
        else:
            return result(False, row.seq, "unknown_algorithm")
        if not _is_hex64(row.event_hash) or not _eq(row.event_hash, expected):
            return result(False, row.seq, None if _is_hex64(row.event_hash) else "malformed_hash")
        if segments and segments[-1]["alg"] == alg and segments[-1]["key_id"] == key_id:
            segments[-1]["to_seq"] = row.seq
            segments[-1]["count"] += 1
        else:
            segments.append({"alg": alg, "key_id": key_id, "from_seq": row.seq, "to_seq": row.seq, "count": 1})
        prev, expected_seq, checked = row.event_hash, expected_seq + 1, checked + 1
    if head_problem is not None:
        return result(False, head.seq, head_problem[0], **head_problem[1])
    if sealed and last_key_id is not None and head.head_key_id != last_key_id:
        return result(False, checked + 1, "key_regression", key_id=head.head_key_id)
    if head is None:
        if checked == 0:
            return result(True)
        again = _load_head(db, organization_id)     # the first event may have been committed during the scan
        return {"_retry": True} if again is not None else result(False, checked + 1, "head_mismatch")
    if head.seq != checked or not _eq(head.event_hash, prev):
        return result(False, checked + 1, "head_mismatch")
    seen_seq, seen_hash = head.seq, head.event_hash     # the ORM row is refreshed in place by the next _load_head
    beyond = db.execute(select(func.max(EnterpriseAuditEvent.seq)).where(
        EnterpriseAuditEvent.organization_id == organization_id,
        EnterpriseAuditEvent.seq > seen_seq)).scalar()
    if beyond is not None:                          # appended meanwhile (head moved) or events outside the head
        moved = _load_head(db, organization_id)
        if moved is not None and (moved.seq != seen_seq or moved.event_hash != seen_hash):
            return {"_retry": True}
        return result(False, checked + 1, "head_mismatch")
    problem = _boundary_problem(db, organization_id, ring, first_seq, checked, require_boundaries)
    if problem is not None:
        return result(False, problem[1], problem[0], **problem[2])
    return result(True)


def _boundary_problem(db: Session, organization_id: int, ring, first_seq: dict, checked: int, required: bool):
    """V6-13: compare the recorded key rotation boundaries with the chain. (reason, first_invalid_seq, extra) or None.
    A boundary row is MAC'd with its own key, so an attacker holding only a RETIRED key cannot delete-and-forge the
    newer key's boundary undetected by the chain: after truncating the tail and re-signing with the old key, the newer
    key's boundary points past the head ('boundary_beyond_head') or at a seq that is not that key's first row
    ('boundary_mismatch'). A deleted boundary row is caught by external anchors (audit_anchor.py) and, in strict
    environments, by 'boundary_missing' (every keyed key id needs a boundary). Pre-upgrade chains have no boundary
    rows until `python -m app.audit_seal` backfills them."""
    rows = db.execute(select(EnterpriseAuditKeyBoundary).where(
        EnterpriseAuditKeyBoundary.organization_id == organization_id)
        .execution_options(populate_existing=True)).scalars().all()
    for b in sorted(rows, key=lambda r: r.from_seq):
        key = None if ring is None else ring.get(b.key_id)
        if key is None:
            return "key_unavailable", b.from_seq, {"key_id": b.key_id}
        if not _is_hex64(b.mac) or not _eq(b.mac, compute_boundary_mac(organization_id, b.key_id, key, b.from_seq)):
            return "boundary_invalid", b.from_seq, {"key_id": b.key_id}
        if b.from_seq > checked:
            return "boundary_beyond_head", checked + 1, {"key_id": b.key_id}
        if first_seq.get(b.key_id) != b.from_seq:
            return "boundary_mismatch", b.from_seq, {"key_id": b.key_id}
    if required:
        have = {b.key_id for b in rows}
        for key_id, seq in first_seq.items():
            if key_id not in have:
                return "boundary_missing", seq, {"key_id": key_id}
    return None


@event.listens_for(EnterpriseAuditEvent, "before_update")
def _audit_no_update(mapper, connection, target):
    raise ProblemError(500, "audit_immutable", "Audit events are append-only")


@event.listens_for(EnterpriseAuditEvent, "before_delete")
def _audit_no_delete(mapper, connection, target):
    raise ProblemError(500, "audit_immutable", "Audit events are append-only")


@event.listens_for(Session, "do_orm_execute")
def _audit_no_bulk_dml(state):
    """Block Query.delete()/update() and session.execute(update/delete(EnterpriseAuditEvent))."""
    if (state.is_update or state.is_delete) and any(
            m.class_ is EnterpriseAuditEvent for m in state.all_mappers):
        raise ProblemError(500, "audit_immutable", "Audit events are append-only")


# --- outbox -------------------------------------------------------------------
_last_outbox_ts: datetime | None = None
_outbox_ts_lock = threading.Lock()


def _monotonic_now() -> datetime:
    """Strictly increasing per process, so (created_at, id) order equals enqueue order even when the OS clock
    resolution (Windows ~15ms) would give equal timestamps and a random uuid would decide."""
    global _last_outbox_ts
    with _outbox_ts_lock:
        t = now_utc()
        if _last_outbox_ts is not None and t <= _last_outbox_ts:
            t = _last_outbox_ts + timedelta(microseconds=1)
        _last_outbox_ts = t
        return t


def _lock_outbox_aggregate(db: Session, organization_id: int, aggregate_type: str, aggregate_id: str) -> None:
    """PostgreSQL only: serialise enqueues for ONE aggregate until commit/rollback (transaction-scoped advisory lock).

    `seq` is drawn by the INSERT that follows, i.e. AFTER this lock is held; the lock is held until the transaction ends. So a
    second transaction that enqueues for the same (organization, aggregate_type, aggregate_id) cannot draw its seq until the first
    has committed or rolled back: within an aggregate, seq order == commit order, and the relay can never see a later-seq row of an
    aggregate while an earlier-seq row of it is still uncommitted. (A 64-bit hash collision only over-serialises two aggregates.)
    Cross-aggregate commit skew is NOT prevented and not promised (docs/01-architecture/platform-architecture/EVENTING.md).
    """
    if db.get_bind().dialect.name != "postgresql":
        return
    key = f"outbox:{organization_id}:{aggregate_type}:{aggregate_id}"
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": key})


def enqueue_outbox_event(db: Session, organization_id: int, event_type: str, aggregate_type: str,
                         aggregate_id, payload: dict) -> OutboxEvent:
    """Write a versioned event (e.g. aurora.approval.requested.v1) in the caller's transaction.

    Fail closed: the type must be registered in app.event_contracts and the payload must carry the registered required keys,
    otherwise EventContractError (a ValueError) is raised and nothing is written."""
    if not event_type.startswith("aurora.") or not event_type.rsplit(".", 1)[-1].startswith("v"):
        raise ValueError("event_type must look like aurora.<domain>.<name>.v<N>")
    from app.event_contracts import validate_event
    validate_event(event_type, aggregate_type, payload)
    _lock_outbox_aggregate(db, organization_id, aggregate_type, str(aggregate_id))
    db.flush()      # earlier rows of this transaction are visible to the max() below
    next_seq = (db.execute(select(func.max(OutboxEvent.aggregate_seq)).where(
        OutboxEvent.organization_id == organization_id, OutboxEvent.aggregate_type == aggregate_type,
        OutboxEvent.aggregate_id == str(aggregate_id))).scalar() or 0) + 1     # under the lock; uq_outbox_aggregate_seq is the backstop
    row = OutboxEvent(
        id=str(uuid.uuid4()), organization_id=organization_id, event_type=event_type,
        aggregate_type=aggregate_type, aggregate_id=str(aggregate_id),
        payload=json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str),
        correlation_id=get_correlation_id(), created_at=_monotonic_now(), aggregate_seq=next_seq,
    )
    db.add(row)
    db.flush()
    return row


# --- cursor pagination ----------------------------------------------------------
def encode_cursor(value: int) -> str:
    return base64.urlsafe_b64encode(json.dumps({"after": value}).encode()).decode().rstrip("=")


def decode_cursor(cursor: str | None) -> int | None:
    if not cursor:
        return None
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        value = json.loads(raw)["after"]
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_CURSOR_VALUE:
            raise ValueError("cursor out of range")  # also rejects Infinity/NaN/floats/true
        return value
    except (ValueError, KeyError, TypeError, OverflowError, json.JSONDecodeError):
        raise ProblemError(400, "invalid_cursor", "Cursor is malformed")


# --- idempotency ----------------------------------------------------------------
def request_fingerprint(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def idempotency_lookup(db: Session, ctx: TenantContext, scope: str, key: str, fingerprint: str):
    """Return (status, body) of a stored response, None if the key is new; 422 on key reuse with other payload."""
    rec = db.query(IdempotencyRecord).filter_by(
        organization_id=ctx.organization_id, user_id=ctx.user.id, scope=scope, key=key).first()
    if rec is None:
        return None
    if rec.request_hash != fingerprint:
        raise ProblemError(422, "idempotency_key_reuse", "Idempotency-Key was already used with a different request")
    return rec.response_status, json.loads(rec.response_body)


def idempotency_store(db: Session, ctx: TenantContext, scope: str, key: str, fingerprint: str,
                      status: int, body: dict) -> None:
    db.add(IdempotencyRecord(organization_id=ctx.organization_id, user_id=ctx.user.id, scope=scope, key=key,
                             request_hash=fingerprint, response_status=status,
                             response_body=json.dumps(body, default=str)))


IDEMPOTENCY_PENDING = 0                       # response_status of a reserved, not yet completed key
IDEMPOTENCY_PENDING_TTL = timedelta(minutes=15)   # a reservation older than this is a crashed request: take over


def idempotency_reserve(db: Session, ctx: TenantContext, scope: str, key: str, fingerprint: str):
    """Reserve the key BEFORE any side effect and commit it (I3B-3). Returns None when the caller now owns the
    reservation (must `idempotency_complete` or `idempotency_release`), or (status, body) of a stored response.
    409 `idempotency_in_progress` while another live request holds it; 422 on key reuse with another payload."""
    for _ in range(3):
        rec = db.query(IdempotencyRecord).filter_by(
            organization_id=ctx.organization_id, user_id=ctx.user.id, scope=scope, key=key).first()
        if rec is None:
            db.add(IdempotencyRecord(organization_id=ctx.organization_id, user_id=ctx.user.id, scope=scope, key=key,
                                     request_hash=fingerprint, response_status=IDEMPOTENCY_PENDING,
                                     response_body="{}"))
            try:
                db.commit()
                return None
            except IntegrityError:        # a concurrent request reserved it first: re-read
                db.rollback()
                continue
        if rec.request_hash != fingerprint:
            raise ProblemError(422, "idempotency_key_reuse", "Idempotency-Key was already used with a different request")
        if rec.response_status != IDEMPOTENCY_PENDING:
            return rec.response_status, json.loads(rec.response_body)
        if _aware(rec.created_at) <= now_utc() - IDEMPOTENCY_PENDING_TTL:   # stale: compare-and-swap takeover
            res = db.execute(update(IdempotencyRecord).where(
                IdempotencyRecord.id == rec.id, IdempotencyRecord.response_status == IDEMPOTENCY_PENDING,
                IdempotencyRecord.created_at == rec.created_at).values(created_at=now_utc())
                .execution_options(synchronize_session=False))
            db.commit()
            if res.rowcount == 1:
                return None
            continue
        raise ProblemError(409, "idempotency_in_progress", "A request with this Idempotency-Key is in progress")
    raise ProblemError(409, "idempotency_in_progress", "A request with this Idempotency-Key is in progress")


def idempotency_complete(db: Session, ctx: TenantContext, scope: str, key: str, status: int, body: dict) -> None:
    """Store the response on the reservation (in the caller's transaction, committed with the run's rows)."""
    db.execute(update(IdempotencyRecord).where(
        IdempotencyRecord.organization_id == ctx.organization_id, IdempotencyRecord.user_id == ctx.user.id,
        IdempotencyRecord.scope == scope, IdempotencyRecord.key == key).values(
        response_status=status, response_body=json.dumps(body, default=str))
        .execution_options(synchronize_session=False))


def idempotency_release(db: Session, ctx: TenantContext, scope: str, key: str) -> None:
    """Drop a reservation that produced no stored response (refused/failed before running); caller commits."""
    db.execute(delete(IdempotencyRecord).where(
        IdempotencyRecord.organization_id == ctx.organization_id, IdempotencyRecord.user_id == ctx.user.id,
        IdempotencyRecord.scope == scope, IdempotencyRecord.key == key,
        IdempotencyRecord.response_status == IDEMPOTENCY_PENDING).execution_options(synchronize_session=False))


def purge_expired_idempotency(db: Session, older_than_days: int = 7) -> int:
    """TTL cleanup for idempotency records (call from a periodic job)."""
    cutoff = now_utc() - timedelta(days=older_than_days)
    from app.rls_system import system_scope
    with system_scope(db, "idempotency_purge"):       # TTL sweep across tenants (docs/01-architecture/data-architecture/STRICT_RLS.md)
        result = db.execute(delete(IdempotencyRecord).where(IdempotencyRecord.created_at < cutoff))
    db.commit()
    return result.rowcount or 0


# --- approval consumption ---------------------------------------------------------
# operations consumed only by their dedicated endpoint (the generic /approvals/{id}/consume refuses them, I3B-2)
RESERVED_OPERATION_PREFIXES = ("agent.result.", "engineering.")
BINDING_FIELDS = ("operation", "target_type", "target_id", "artifact_digest", "policy_version")
DEFAULT_APPROVAL_TTL = timedelta(hours=24)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def check_approval_usable(row: EnterpriseApproval, binding: dict, now: datetime | None = None) -> str | None:
    """Return None if the approval may be used for exactly `binding`, else a machine-readable reason."""
    now = now or now_utc()
    if row.status != "granted":
        return "not_granted"
    if row.consumed_at is not None:
        return "already_consumed"
    if row.expires_at is None or _aware(row.expires_at) <= now:   # NULL (pre-increment-2 rows) = expired
        return "expired"
    if any(binding.get(f) != getattr(row, f) for f in BINDING_FIELDS):
        return "binding_mismatch"
    if row.policy_version != CURRENT_POLICY_VERSION:
        return "policy_version_stale"
    return None


def verify_approval(db: Session, organization_id: int, approval_id: str, binding: dict) -> str | None:
    """Read-only check (no consumption). Returns None when usable, else the reason."""
    row = db.get(EnterpriseApproval, approval_id)
    if row is None or row.organization_id != organization_id:
        return "not_found"
    return check_approval_usable(row, binding)


def consume_approval(db: Session, organization_id: int, actor_user_id: int, approval_id: str, binding: dict):
    """Atomically use a granted approval exactly once for exactly this binding.

    Locks the row, re-checks status/expiry/consumption/binding/policy version at USE time, marks it consumed,
    audits and emits aurora.approval.consumed.v1 in the caller's transaction (caller commits). On refusal the
    denial is audited and committed, then ProblemError 409 is raised.
    """
    row = db.execute(select(EnterpriseApproval).where(
        EnterpriseApproval.id == approval_id, EnterpriseApproval.organization_id == organization_id)
        .with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if row is None:
        raise ProblemError(404, "approval_not_found", "Approval not found")
    reason = check_approval_usable(row, binding)
    if reason:
        append_audit_event(db, organization_id, actor_user_id, "approval.consume_denied", "approval", row.id,
                           {"reason": reason})
        db.commit()
        raise ProblemError(409, f"approval_{reason}", f"Approval cannot be used: {reason}")
    row.consumed_at, row.consumed_by = now_utc(), actor_user_id
    append_audit_event(db, organization_id, actor_user_id, "approval.consumed", "approval", row.id,
                       {k: getattr(row, k) for k in BINDING_FIELDS})
    enqueue_outbox_event(db, organization_id, "aurora.approval.consumed.v1", "approval", row.id,
                         {"id": row.id, **{k: getattr(row, k) for k in BINDING_FIELDS}})
    db.flush()
    return row


# --- outbox relay -----------------------------------------------------------------
RELAY_LOCK_KEY = 0x41555231  # 'AUR1': at most one relay publishes at a time (cluster-wide) on PostgreSQL


RELAY_MAX_ATTEMPTS = 5   # poison events (non-transient publish errors) are dead-lettered after this many tries
_TRANSIENT_NAMES = {"ConnectionError", "TimeoutError", "BusyLoadingError", "ReadOnlyError", "ClusterDownError",
                    "MasterDownError", "TryAgainError"}


_REDIS_POISON_NAMES = frozenset({"DataError", "ResponseError", "InvalidResponse"})   # exact class names only


def _is_transient_publish_error(exc: BaseException) -> bool:
    """Is this publish failure a property of Redis / the network (affects EVERY event) rather than of this event?

    Transient (back off, never counted against the event): builtin connection/timeout/OS errors and every redis-py
    error EXCEPT the payload errors below, so Sentinel `MasterNotFoundError`, `AuthenticationError`, `NoPermissionError`,
    `OutOfMemoryError`, `ReadOnlyError`, `BusyLoadingError`, cluster errors... never dead-letter good events during a
    failover / OOM / credential rotation (V6-05). Poison = a payload-specific error: redis `DataError` (value cannot be
    encoded), a plain `ResponseError` / `InvalidResponse` (server rejected this command), or any non-redis exception
    (e.g. TypeError/ValueError from the event data). Matching is by MRO class names + module, so it needs no redis import.
    """
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    cls = type(exc)
    if cls.__name__ in _TRANSIENT_NAMES:
        return True
    is_redis = any((c.__module__ or "").split(".")[0] == "redis" and c.__name__ == "RedisError" for c in cls.__mro__)
    return is_redis and cls.__name__ not in _REDIS_POISON_NAMES


def _record_relay_failure(db: Session, event_id: str, exc: BaseException) -> bool:
    """Count a poison failure on the event; dead-letter it (skipped by the relay, kept for operators) at the limit."""
    db.execute(update(OutboxEvent).where(OutboxEvent.id == event_id).values(
        attempts=OutboxEvent.attempts + 1, last_error=type(exc).__name__[:200]).execution_options(synchronize_session=False))
    attempts = db.execute(select(OutboxEvent.attempts).where(OutboxEvent.id == event_id)).scalar() or 0
    dead = attempts >= RELAY_MAX_ATTEMPTS
    if dead:
        db.execute(update(OutboxEvent).where(OutboxEvent.id == event_id).values(dead_lettered_at=now_utc())
                   .execution_options(synchronize_session=False))
    db.commit()
    if dead:
        import logging
        logging.getLogger("ai_business_os.outbox").error(
            "outbox event %s dead-lettered after %d failed publishes (%s)", event_id, attempts, type(exc).__name__)
    return dead


def _outbox_order_key(model):
    """The relay's total order: seq (PostgreSQL), then (created_at, id) where there is no sequence (SQLite tests)."""
    return tuple_(func.coalesce(model.seq, 0), model.created_at, model.id)


def _held_by_dead_letter(model=OutboxEvent):
    """SQL predicate: an EARLIER event of the same (organization_id, aggregate_type, aggregate_id) is dead-lettered and not
    published, so this event must wait (per-aggregate order is never traded for progress; a requeue releases it)."""
    d = aliased(OutboxEvent)
    return exists().where(
        d.organization_id == model.organization_id, d.aggregate_type == model.aggregate_type,
        d.aggregate_id == model.aggregate_id, d.published_at.is_(None), d.dead_lettered_at.is_not(None),
        _outbox_order_key(d) < _outbox_order_key(model))


def outbox_backlog_stats(db: Session) -> dict[str, int]:
    """{'dead_lettered', 'held'}: dead-lettered unpublished events, and live events held behind one of them."""
    dead = db.execute(select(func.count()).select_from(OutboxEvent).where(
        OutboxEvent.published_at.is_(None), OutboxEvent.dead_lettered_at.is_not(None))).scalar() or 0
    held = 0
    if dead:
        held = db.execute(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.published_at.is_(None), OutboxEvent.dead_lettered_at.is_(None), _held_by_dead_letter())).scalar() or 0
    return {"dead_lettered": int(dead), "held": int(held)}


def _xadd_maxlen() -> int:
    from app.config import settings
    return int(settings.outbox_stream_maxlen)


def relay_outbox_events_once(db: Session, redis_client, limit: int = 100, stream: str | None = None) -> int:
    """Publish unpublished outbox_events to the Redis events stream (distributed_runtime.EVENT_STREAM), in order.

    Per-aggregate order (Phase 6): an event is never published while an EARLIER event (lower seq) of the same aggregate is
    unpublished. A dead-lettered earlier event HOLDS the aggregate's later events (not skipped; counted in
    aurora_outbox_held_events and visible through outbox_backlog_stats) until an operator requeues it. Commit order (PostgreSQL):
    enqueue takes a transaction-scoped advisory lock per aggregate BEFORE drawing seq (_lock_outbox_aggregate), so within an
    aggregate seq order == commit order and the relay never sees a later row while an earlier one is uncommitted. There is NO
    global order guarantee across aggregates or tenants.

    Ordering (I2B-5, I3B-5): a single PostgreSQL session-level advisory lock (held on a dedicated connection) lets
    only one relay publish at a time. Order is the DATABASE sequence `seq` (assigned at insert, so no cross-host
    clock skew), with (created_at, id) as the tiebreak/fallback where there is no sequence (SQLite tests). The lock
    connection is probed before every publish (I3B-4): if it died, PostgreSQL has released the lock and this relay
    stops instead of racing a second publisher; on any unlock failure the connection is invalidated, never returned
    to the pool holding the lock. A non-transient publish failure counts against the event and after
    RELAY_MAX_ATTEMPTS it is dead-lettered (`dead_lettered_at`) so one poison event cannot block every tenant;
    transient (connection/timeout) errors never count. No row locks or open transaction are held during Redis I/O.
    Delivery is at-least-once; consumers dedupe on `event_id`. Run unscoped (no RLS org context).
    """
    from app.distributed_runtime import EVENT_STREAM
    bind = db.get_bind()
    lock_conn = None
    try:
        if bind.dialect.name == "postgresql":
            lock_conn = bind.connect()
            got = lock_conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": RELAY_LOCK_KEY}).scalar()
            lock_conn.commit()
            if not got:
                return 0
        rows = db.execute(select(OutboxEvent).where(OutboxEvent.published_at.is_(None),
                                                    OutboxEvent.dead_lettered_at.is_(None),
                                                    ~_held_by_dead_letter())
                          .order_by(OutboxEvent.seq, OutboxEvent.created_at, OutboxEvent.id).limit(limit)
                          ).scalars().all()
        from app.event_contracts import build_envelope
        batch = [(r.id, build_envelope(r), (r.organization_id, r.aggregate_type, r.aggregate_id)) for r in rows]
        db.commit()  # end the read transaction: nothing is held during network I/O
        done: list[str] = []
        held_now: set[tuple] = set()      # aggregates whose event was dead-lettered in THIS batch: their later events wait
        maxlen = _xadd_maxlen()
        try:
            for event_id, fields, aggregate in batch:
                if aggregate in held_now:
                    continue
                if lock_conn is not None:   # raises if the lock connection died: the lock is gone, stop publishing
                    lock_conn.execute(text("SELECT 1"))
                    lock_conn.commit()
                try:
                    redis_client.xadd(stream or EVENT_STREAM, fields, maxlen=maxlen, approximate=True)
                except Exception as exc:
                    if _is_transient_publish_error(exc):
                        OUTBOX_PUBLISH_FAILURES.labels("transient").inc()
                        raise
                    OUTBOX_PUBLISH_FAILURES.labels("poison").inc()
                    if _record_relay_failure(db, event_id, exc):
                        held_now.add(aggregate)     # dead-lettered: other aggregates go on, this one is HELD (not skipped)
                        continue
                    raise
                done.append(event_id)
        finally:
            if done:
                db.execute(update(OutboxEvent).where(OutboxEvent.id.in_(done)).values(published_at=now_utc())
                           .execution_options(synchronize_session=False))
                db.commit()
                OUTBOX_PUBLISHED.inc(len(done))   # counted once the published_at mark is committed
            try:                                   # backlog gauges: dead-lettered / held counts after this pass (never fails the relay)
                stats = outbox_backlog_stats(db)
                OUTBOX_DEAD_LETTERED.set(stats["dead_lettered"])
                OUTBOX_HELD.set(stats["held"])
                db.commit()
            except Exception:
                db.rollback()
        return len(done)
    finally:
        if lock_conn is not None:
            try:
                lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": RELAY_LOCK_KEY})
                lock_conn.commit()
            except Exception:
                import logging
                logging.getLogger("ai_business_os.outbox").warning("relay lock release failed; discarding connection",
                                                                   exc_info=True)
                try:
                    lock_conn.invalidate()     # closes the DBAPI connection: PostgreSQL drops its session locks
                except Exception:
                    pass
            finally:
                lock_conn.close()


# --- RLS deployment check (I2B-1) -------------------------------------------------
def rls_role_problems(connection) -> list[str]:
    """Reasons the current DB role would bypass Row-Level Security ([] = enforced or not PostgreSQL)."""
    if connection.dialect.name != "postgresql":
        return []
    row = connection.execute(text(
        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).first()
    if row is None:
        return ["role_unknown"]
    return [name for flag, name in ((row[0], "superuser"), (row[1], "bypassrls")) if flag]


RELAXED_ENVIRONMENTS = frozenset({"test", "development", "dev", "local"})
RLS_PROTECTED_TABLES = ("enterprise_audit_events", "enterprise_audit_heads", "enterprise_audit_key_boundaries",
                        "enterprise_approvals", "outbox_events",
                        "idempotency_records", "tasks", "kernel_agent_executions", "kernel_kill_switches",
                        "kernel_tenant_allowlists",
                        # legacy software factory (migration 0030, increment 7)
                        "software_projects", "software_tasks", "software_task_runs", "software_task_run_events",
                        "software_repair_attempts", "software_repair_cycle_reports",
                        # legacy tasks family (migration 0033, increment 8)
                        "task_comments", "agent_executions", "ai_ceo_plan_approvals",
                        # legacy finance + CRM (migration 0034, increment 9)
                        "customers", "projects", "products", "finance_entries",
                        # legacy members (migration 0035, increment 10b)
                        "memberships",
                        # membership invitations (migration 0039, increment 10e)
                        "membership_invitations",
                        # task journey persistence (migration 0042, Phase 1)
                        "task_events", "task_plans", "task_steps", "execution_artifacts", "verification_records",
                        "workflow_history_events", "workflow_activity_results",
                        # legacy audit stream (migration 0043, Phase 1)
                        "audit_logs",
                        # AI gateway (migration 0044, Phase 2)
                        "ai_tenant_policies", "ai_usage_records", "ai_budget_counters",
                        # engineering intelligence (migration 0045, Phase 3)
                        "engineering_repositories",
                        # AI governance (migration 0047)
                        "ai_model_approvals", "ai_egress_policies", "ai_egress_audit",
                        # AI provider controls + public-query confirmations (migration 0048)
                        "ai_provider_tenant_controls", "ai_public_query_confirmations",
                        # consumer inbox + per-aggregate version cursor (migration 0050, Phase 6)
                        "processed_events", "consumer_aggregate_cursors",
                        # in-app notifications (migration 0051, Phase 7)
                        "notifications",
                        # software product manufacturing center (migration 0052)
                        "factory_products", "factory_product_versions", "factory_jobs", "factory_trace_links",
                        "factory_events")


def is_strict_environment(environment: str | None) -> bool:
    """Fail closed (I3B-6): only an explicit allow-list is relaxed; 'staging', 'live', 'prd', ' production',
    an empty or unknown value are all treated as production."""
    return (environment or "").strip().lower() not in RELAXED_ENVIRONMENTS


def rls_policy_problems(connection) -> list[str]:
    """Tables where RLS is not enabled+forced or the tenant_isolation policy is missing (PostgreSQL only)."""
    if connection.dialect.name != "postgresql":
        return []
    rows = {r[0]: (r[1], r[2]) for r in connection.execute(text(
        "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = current_schema() AND c.relname = ANY(:t)"),
        {"t": list(RLS_PROTECTED_TABLES)})}
    with_policy = {r[0] for r in connection.execute(text(
        "SELECT tablename FROM pg_policies WHERE schemaname = current_schema() AND policyname = 'tenant_isolation' "
        "AND tablename = ANY(:t)"), {"t": list(RLS_PROTECTED_TABLES)})}
    problems = []
    for table in RLS_PROTECTED_TABLES:
        if table not in rows:
            problems.append(f"rls_table_missing:{table}")
        elif not (rows[table][0] and rows[table][1]):
            problems.append(f"rls_not_forced:{table}")
        elif table not in with_policy:
            problems.append(f"rls_policy_missing:{table}")
    return problems


def enforce_rls_role(engine, environment: str, logger=None) -> list[str]:
    """Startup check. Outside the relaxed environments (test/development/dev/local) it FAILS CLOSED: refuses to start
    when the role bypasses RLS, when RLS/policies are missing on a protected table, or when the check itself cannot
    complete (database unreachable). In relaxed environments it only warns."""
    import logging
    log = logger or logging.getLogger("ai_business_os.rls")
    strict = is_strict_environment(environment)
    try:
        with engine.connect() as conn:
            problems = rls_role_problems(conn) + rls_policy_problems(conn)
    except Exception as exc:
        record_rls_check([], check_failed=True)
        log.error("RLS startup check could not complete (strict=%s)", strict, exc_info=True,
                  extra={"rls_check": "check_failed", "strict": strict})
        if strict:
            raise RuntimeError("Could not verify the database role / Row-Level Security at startup; refusing to "
                               "start (fail closed)") from exc
        log.warning("Could not verify the database role for Row-Level Security", exc_info=True)
        return []
    record_rls_check(problems)
    if problems:
        log.error("RLS check found problems", extra={"rls_problems": problems, "strict": strict})
        msg = ("Row-Level Security is not enforced (%s): tenant isolation relies on application code only. "
               "Run the app as a NOSUPERUSER NOBYPASSRLS role and migrations as a separate owner role."
               % ", ".join(problems))
        if strict:
            raise RuntimeError(msg)
        log.warning(msg)
    return problems
