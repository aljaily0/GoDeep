"""External anchoring of audit-chain heads (V6-02 / V6-13 follow-up, docs/01-architecture/platform-architecture/AUDIT_ANCHORING_V6_13.md).

A chain whose rows AND head sit in the same database can be truncated or rewritten by whoever holds the signing keys
(or a retired key, V6-13). An anchor copies (org, seq, head hash, head MAC / key id, timestamp) to storage the database
attacker cannot write, signed with a SEPARATE anchoring key (AUDIT_ANCHOR_KEY). Verification then proves the database
chain still contains every anchored head: a shorter chain ("truncated_below_anchor") or a different hash at an anchored
seq ("rewritten_below_anchor") is detected even when the attacker re-signed the whole tail correctly.

Port: `AuditAnchorSink` (publish / read_latest). Adapters: `FileAnchorSink` (local path or mounted object-store/NFS,
write-once files, one per (org, seq)) and `WebhookAnchorSink` (optional, publish-only, disabled unless
AUDIT_ANCHOR_WEBHOOK_URL is set). Key material never appears in logs, exceptions or anchors; only key ids do.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Callable, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit_keys import AuditKeyConfigError, AuditKeyRing, build_keyring, hmac_hex
from app.metrics import AUDIT_ANCHOR_FAILURES, AUDIT_ANCHOR_LAST_SUCCESS, AUDIT_ANCHORS_PUBLISHED

log = logging.getLogger("ai_business_os.integrity")

ANCHOR_VERSION = 1
VERIFY_LAST_ANCHORS = 50          # newest anchors compared on each verification (the latest alone covers any rewrite)
_FILE_RE = re.compile(r"^(\d{12})\.json$")


class AnchorSinkError(RuntimeError):
    """The sink could not store / read anchors. Messages never contain key material."""


class AnchorConflict(AnchorSinkError):
    """An anchor for the same (organization, seq) already exists with a DIFFERENT head hash: the chain was rewritten."""


class AuditAnchorSink(Protocol):
    name: str

    def publish(self, anchor: dict) -> str:
        """Store the anchor (write-once). Returns 'written' or 'exists' (identical anchor already stored)."""

    def read_latest(self, organization_id: int, limit: int) -> list[dict] | None:
        """Newest-first anchors of one organization; None when the sink cannot be read back (publish-only)."""


# --- anchor documents ---------------------------------------------------------------------------------------------
def _canonical(body: dict) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def build_anchor(organization_id: int, seq: int, head_hash: str, head_mac: str | None, head_key_id: str | None,
                 anchor_key_id: str, anchor_key: bytes, now: datetime | None = None) -> dict:
    at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    body = {"kind": "audit-anchor", "v": ANCHOR_VERSION, "organization_id": organization_id, "seq": seq,
            "head_hash": head_hash, "head_mac": head_mac, "head_key_id": head_key_id, "anchored_at": at,
            "anchor_key_id": anchor_key_id}
    return {**body, "sig": hmac_hex(anchor_key, _canonical(body))}


def anchor_problem(anchor, ring: AuditKeyRing | None, organization_id: int | None = None) -> str | None:
    """None when the anchor is well-formed and its signature verifies, else a short reason."""
    if not isinstance(anchor, dict) or anchor.get("kind") != "audit-anchor" or anchor.get("v") != ANCHOR_VERSION:
        return "anchor_invalid"
    body = {k: v for k, v in anchor.items() if k != "sig"}
    if not isinstance(anchor.get("seq"), int) or not isinstance(anchor.get("organization_id"), int) \
            or not isinstance(anchor.get("head_hash"), str) or not isinstance(anchor.get("sig"), str):
        return "anchor_invalid"
    if organization_id is not None and anchor["organization_id"] != organization_id:
        return "anchor_invalid"
    key = None if ring is None else ring.get(str(anchor.get("anchor_key_id")))
    if key is None:
        return "anchor_key_unavailable"
    if not hmac.compare_digest(anchor["sig"].encode("utf-8"), hmac_hex(key, _canonical(body)).encode("utf-8")):
        return "anchor_signature_invalid"
    return None


# --- adapters -----------------------------------------------------------------------------------------------------
class FileAnchorSink:
    """Append-only, write-once files `<root>/org-<id>/<seq:012d>.json`. The files are linked into place atomically
    (os.link fails when the name exists, so an anchor is never overwritten) and marked read-only. Point `root` at a
    location the application database host cannot modify, e.g. an object-store mount with retention/WORM or a
    separately permissioned volume; the sink itself cannot enforce more than write-once-by-this-process."""
    name = "file"

    def __init__(self, root: str):
        if not root:
            raise AnchorSinkError("AUDIT_ANCHOR_DIR is empty")
        self.root = root

    def _dir(self, organization_id: int) -> str:
        return os.path.join(self.root, f"org-{int(organization_id):010d}")

    def publish(self, anchor: dict) -> str:
        directory = self._dir(anchor["organization_id"])
        final = os.path.join(directory, f"{int(anchor['seq']):012d}.json")
        try:
            os.makedirs(directory, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(json.dumps(anchor, sort_keys=True, indent=1).encode("utf-8"))
                    fh.flush()
                    os.fsync(fh.fileno())
                try:
                    os.link(tmp, final)
                except FileExistsError:
                    existing = self._read_file(final)
                    if existing.get("head_hash") == anchor["head_hash"]:
                        return "exists"
                    raise AnchorConflict("anchor_conflict: an anchor with this seq exists with a different head hash")
                os.unlink(tmp)              # tmp and final share one inode: drop the temp name first, then lock it
                try:
                    os.chmod(final, 0o444)
                except OSError:
                    pass
                return "written"
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        except AnchorSinkError:
            raise
        except OSError as exc:
            raise AnchorSinkError(f"file sink write failed: {type(exc).__name__}") from None

    @staticmethod
    def _read_file(path: str) -> dict:
        try:
            with open(path, "rb") as fh:
                data = json.loads(fh.read().decode("utf-8"))
        except (OSError, ValueError) as exc:
            raise AnchorSinkError(f"anchor file unreadable: {os.path.basename(path)} ({type(exc).__name__})") from None
        if not isinstance(data, dict):
            raise AnchorSinkError(f"anchor file malformed: {os.path.basename(path)}")
        return data

    def read_latest(self, organization_id: int, limit: int = VERIFY_LAST_ANCHORS) -> list[dict]:
        directory = self._dir(organization_id)
        try:
            names = sorted((n for n in os.listdir(directory) if _FILE_RE.match(n)), reverse=True)
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise AnchorSinkError(f"file sink read failed: {type(exc).__name__}") from None
        out = []
        for n in names[:limit]:
            doc = self._read_file(os.path.join(directory, n))
            if doc.get("seq") != int(_FILE_RE.match(n).group(1)):
                raise AnchorSinkError(f"anchor file name does not match its seq: {n}")
            out.append(doc)
        return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class WebhookAnchorSink:
    """Optional publish-only adapter: POSTs the signed anchor as JSON. Not readable, so it cannot be used for
    verification; use it in addition to the file sink (e.g. to a collector that writes to WORM storage). Redirects
    are not followed; any non-2xx answer or network error is a failure (never a silent success)."""
    name = "webhook"

    def __init__(self, url: str, timeout: float = 5.0, opener: Callable | None = None):
        if not re.match(r"^https?://", url or ""):
            raise AnchorSinkError("AUDIT_ANCHOR_WEBHOOK_URL must be an http(s) URL")
        self.url, self.timeout = url, timeout
        self._open = opener or urllib.request.build_opener(_NoRedirect).open

    def publish(self, anchor: dict) -> str:
        req = urllib.request.Request(self.url, data=_canonical(anchor), method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": "aurora-audit-anchor"})
        try:
            with self._open(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", 200)
        except urllib.error.HTTPError as exc:
            raise AnchorSinkError(f"webhook answered HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise AnchorSinkError(f"webhook unreachable: {type(exc).__name__}") from None
        if not 200 <= status < 300:
            raise AnchorSinkError(f"webhook answered HTTP {status}")
        return "sent"

    def read_latest(self, organization_id: int, limit: int = VERIFY_LAST_ANCHORS):
        return None


class MultiAnchorSink:
    """Publishes to every sink (all are attempted; any failure raises) and reads from the first readable one."""
    name = "multi"

    def __init__(self, sinks: list):
        self.sinks = sinks

    def publish(self, anchor: dict) -> str:
        results, errors = [], []
        for s in self.sinks:
            try:
                results.append(s.publish(anchor))
            except AnchorConflict:
                raise
            except AnchorSinkError as exc:
                errors.append(f"{s.name}: {exc}")
        if errors:
            raise AnchorSinkError("; ".join(errors))
        return "written" if "written" in results or "sent" in results else "exists"

    def read_latest(self, organization_id: int, limit: int = VERIFY_LAST_ANCHORS):
        for s in self.sinks:
            got = s.read_latest(organization_id, limit)
            if got is not None:
                return got
        return None


class AnchorContext:
    def __init__(self, sink: AuditAnchorSink, ring: AuditKeyRing):
        self.sink, self.ring = sink, ring


def anchor_context(config=None) -> AnchorContext | None:
    """Sink + anchoring key ring from settings; None when anchoring is not configured at all (no dir, no webhook).
    Raises AnchorSinkError / AuditKeyConfigError on an inconsistent configuration (callers fail closed)."""
    if config is None:
        from app.config import settings as config
    sinks = []
    if config.audit_anchor_dir:
        sinks.append(FileAnchorSink(config.audit_anchor_dir))
    if config.audit_anchor_webhook_url:
        sinks.append(WebhookAnchorSink(config.audit_anchor_webhook_url, float(config.audit_anchor_webhook_timeout_seconds)))
    if not sinks:
        return None
    ring = build_keyring(config.audit_anchor_key, config.audit_anchor_key_id, config.audit_anchor_previous_keys)
    if ring.current() is None:
        raise AuditKeyConfigError("AUDIT_ANCHOR_KEY is required when an anchor sink is configured")
    return AnchorContext(sinks[0] if len(sinks) == 1 else MultiAnchorSink(sinks), ring)


# --- verification -------------------------------------------------------------------------------------------------
def verify_against_anchors(db: Session, organization_id: int, ctx: AnchorContext, limit: int = VERIFY_LAST_ANCHORS) -> dict:
    """Compare the database chain with the newest anchors. Run it AFTER verify_audit_chain (which proves internal
    consistency). Result: valid, anchors_checked, latest_anchor_seq, optional reason / first_invalid_seq."""
    from app.models import EnterpriseAuditEvent
    from app.enterprise_core import _load_head
    out = {"valid": True, "anchors_checked": 0, "latest_anchor_seq": None}

    def bad(reason, seq=None):
        return {**out, "valid": False, "reason": reason, "first_invalid_seq": seq}
    try:
        anchors = ctx.sink.read_latest(organization_id, limit)
    except AnchorSinkError:
        return bad("anchor_unreadable")
    if anchors is None:
        return {**out, "readable": False}
    if not anchors:
        return {**out, "reason": "no_anchors"}
    for a in anchors:
        problem = anchor_problem(a, ctx.ring, organization_id)
        if problem:
            return bad(problem)
    head = _load_head(db, organization_id)
    head_seq = head.seq if head is not None else 0
    seqs = sorted({a["seq"] for a in anchors})
    rows = {s: h for s, h in db.execute(select(EnterpriseAuditEvent.seq, EnterpriseAuditEvent.event_hash).where(
        EnterpriseAuditEvent.organization_id == organization_id, EnterpriseAuditEvent.seq.in_(seqs)))}
    out["latest_anchor_seq"] = max(seqs)
    for a in sorted(anchors, key=lambda x: x["seq"], reverse=True):
        if a["seq"] > head_seq or a["seq"] not in rows:
            return bad("truncated_below_anchor", head_seq + 1)
        if rows[a["seq"]] != a["head_hash"]:
            return bad("rewritten_below_anchor", a["seq"])
        out["anchors_checked"] += 1
    return out


def verify_chain_with_anchors(db: Session, organization_id: int, ctx: AnchorContext | None, **kw) -> dict:
    """verify_audit_chain + anchor comparison. The anchor result is added under `anchors`; a failed anchor check makes
    the whole result invalid with its reason (first_invalid_seq set)."""
    from app.enterprise_core import verify_audit_chain
    return apply_anchor_check(db, organization_id, ctx, verify_audit_chain(db, organization_id, **kw))


def apply_anchor_check(db: Session, organization_id: int, ctx: AnchorContext | None, res: dict) -> dict:
    """Add the anchor comparison to an already computed (valid) verify_audit_chain result."""
    if ctx is None or not res["valid"]:
        return res
    anc = verify_against_anchors(db, organization_id, ctx)
    res["anchors"] = anc
    if not anc["valid"]:
        res.update(valid=False, reason=anc["reason"], first_invalid_seq=anc.get("first_invalid_seq"))
    return res


# --- anchoring job ------------------------------------------------------------------------------------------------
def anchor_all_audit_heads(session_factory, ctx: AnchorContext | None = None, *,
                           now: Callable[[], float] | None = None) -> dict:
    """One sweep: for every organization with a VALID chain (internal consistency + existing anchors) whose head is
    newer than its latest anchor, publish a signed anchor of the current head. Never anchors a chain that does not
    verify (it would bless a forgery). Every failure increments aurora_audit_anchor_failures_total{reason} and is
    logged; the last-success gauge only advances when the whole sweep had no failure."""
    import time
    from app.enterprise_core import _load_head, set_rls_org
    from app.models import Company
    now = now or time.time
    counts = {"anchored": 0, "unchanged": 0, "failed": 0, "organizations": 0}

    def fail(reason, org_id=None, **extra):
        counts["failed"] += 1
        AUDIT_ANCHOR_FAILURES.labels(reason).inc()
        log.error("audit anchoring FAILED", extra={"event": "audit_anchor_failed", "reason": reason,
                                                   "organization_id": org_id, **extra})
    try:
        ctx = ctx or anchor_context()
        if ctx is None:
            raise AuditKeyConfigError("no anchor sink configured")
        akey_id, akey = ctx.ring.current()
    except (AuditKeyConfigError, AnchorSinkError, ValueError):
        fail("config")
        return counts
    lister = session_factory()
    try:
        from sqlalchemy import select as _select
        org_ids = [r[0] for r in lister.execute(_select(Company.id).order_by(Company.id))]
    except Exception:
        lister.rollback()
        log.exception("audit anchoring could not list organizations", extra={"event": "audit_anchor_failed"})
        fail("db_error")
        return counts
    finally:
        lister.close()
    counts["organizations"] = len(org_ids)
    for org_id in org_ids:
        db = session_factory()
        try:
            set_rls_org(db, org_id)
            res = verify_chain_with_anchors(db, org_id, ctx)
            if not res["valid"]:
                fail("chain_invalid", org_id, detail=res.get("reason") or "hash_mismatch")
                continue
            if not res.get("last_seq"):
                continue                                        # empty chain: nothing to anchor
            latest = (res.get("anchors") or {}).get("latest_anchor_seq")
            if latest is not None and latest >= res["last_seq"]:
                counts["unchanged"] += 1
                continue
            head = _load_head(db, org_id)
            anchor = build_anchor(org_id, res["last_seq"], res["last_hash"], head.head_mac if head else None,
                                  head.head_key_id if head else None, akey_id, akey)
        except Exception:
            db.rollback()
            log.exception("audit anchoring could not read the chain", extra={"event": "audit_anchor_failed"})
            fail("db_error", org_id)
            continue
        finally:
            db.rollback()
            db.close()
        try:
            ctx.sink.publish(anchor)
        except AnchorConflict:
            fail("anchor_conflict", org_id)
        except AnchorSinkError as exc:
            fail("sink_error", org_id, detail=str(exc))
        else:
            counts["anchored"] += 1
            AUDIT_ANCHORS_PUBLISHED.inc()
    if counts["failed"] == 0:
        AUDIT_ANCHOR_LAST_SUCCESS.set(now())
    log.info("audit anchoring sweep", extra={"event": "audit_anchor_sweep", **counts})
    return counts
