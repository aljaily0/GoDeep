"""V6-13 (retired key re-signs the tail) + external anchoring of audit heads (docs/01-architecture/platform-architecture/AUDIT_ANCHORING_V6_13.md).

Tests using `env` run on in-memory SQLite and, when TEST_DATABASE_URL is set, on real PostgreSQL (migrated schema,
append-only trigger, RLS). Attacks run inside a transaction that is ALWAYS rolled back (as the attacker: DB write access,
triggers bypassed on PostgreSQL), unless the test needs the damage to persist.
"""
import json
import os
import stat
import urllib.error
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session as SASession

import app.integrity_jobs as jobs
from app.audit_anchor import (
    AnchorConflict, AnchorContext, AnchorSinkError, FileAnchorSink, MultiAnchorSink, WebhookAnchorSink,
    anchor_all_audit_heads, anchor_context, anchor_problem, apply_anchor_check, build_anchor, verify_against_anchors,
)
from app.audit_keys import build_keyring
from app.audit_seal import seal_org
from app.config import audit_anchor_problems, settings
from app.enterprise_core import (
    GENESIS_HASH, _load_head, compute_event_hash_keyed, seal_head, verify_audit_chain,
)
from app.models import EnterpriseAuditEvent, EnterpriseAuditKeyBoundary
from tests.test_audit_integrity_increment6 import K1, K2, add_events, integ, keys, val, verify  # noqa: F401
from tests.test_enterprise_core import env  # noqa: F401  (fixture)

K3, AK = "n" * 40, "z" * 40
PREV_K1 = f"k1:{K1}"
SQL_ROWS = ("SELECT id, organization_id, seq, actor_user_id, action, target_type, target_id, details, correlation_id, "
            "occurred_at, prev_hash, hash_key_id FROM enterprise_audit_events WHERE organization_id = :o ORDER BY seq")


def boundaries(Session, org):
    db = Session()
    try:
        return {b.key_id: b.from_seq for b in db.execute(
            select(EnterpriseAuditKeyBoundary).where(EnterpriseAuditKeyBoundary.organization_id == org)).scalars()}
    finally:
        db.close()


def two_key_chain(Session, org, keys):
    """seq 1-3 signed by k1, seq 4-6 signed by k2 (k1 retired)."""
    keys(K1, "k1")
    add_events(Session, org, 3)
    keys(K2, "k2", PREV_K1)
    add_events(Session, org, 3)


# ---------------------------------------------------------------------------------------------- attacker toolbox
def attack(Session, org, fn, *, commit=False, anchors=None):
    """Run `fn(session)` as a privileged DB attacker, then verify. Rolled back unless commit=True."""
    engine = Session.kw["bind"]
    with engine.connect() as conn:
        tx = conn.begin()
        try:
            if engine.dialect.name == "postgresql":
                conn.execute(text("SET LOCAL session_replication_role = replica"))
            with SASession(bind=conn, expire_on_commit=False) as s:
                fn(s)
                s.flush()
                res = verify_audit_chain(s, org)
                if anchors is not None:
                    res = apply_anchor_check(s, org, anchors, res)
                return res
        finally:
            tx.commit() if commit else tx.rollback()


def _entity(r, prev):
    at = datetime.fromisoformat(r.occurred_at) if isinstance(r.occurred_at, str) else r.occurred_at
    return EnterpriseAuditEvent(
        id=r.id, organization_id=r.organization_id, seq=r.seq, actor_user_id=r.actor_user_id, action=r.action,
        target_type=r.target_type, target_id=r.target_id, details=r.details, correlation_id=r.correlation_id,
        occurred_at=at, prev_hash=prev)


def truncate_and_resign(s, org, keep_seq, key_id, key, forged=0):
    """Delete every event after keep_seq, optionally append `forged` new events signed with (key_id, key), and rewrite
    the head + its seal with the same key: what holding a (retired) key allows."""
    s.execute(text("DELETE FROM enterprise_audit_events WHERE organization_id = :o AND seq > :k"), {"o": org, "k": keep_seq})
    last = s.execute(text("SELECT seq, event_hash FROM enterprise_audit_events WHERE organization_id = :o "
                          "AND seq = :k"), {"o": org, "k": keep_seq}).one()
    seq, prev = last.seq, last.event_hash
    for i in range(forged):
        seq += 1
        e = EnterpriseAuditEvent(id=str(uuid.uuid4()), organization_id=org, seq=seq, actor_user_id=None,
                                 action="attacker.event", target_type="t", target_id=str(i), details="{}",
                                 correlation_id="", occurred_at=datetime.now(timezone.utc), prev_hash=prev,
                                 hash_alg="hmac-sha256", hash_key_id=key_id, event_hash="")
        e.event_hash = compute_event_hash_keyed(e, key_id, key)
        s.add(e)
        s.flush()
        prev = e.event_hash
    head = _load_head(s, org)
    head.seq, head.event_hash = seq, prev
    seal_head(head, key_id, key, head.keyed_since_seq)


def rewrite_from(s, org, from_seq, keymap: dict, new_details='{"forged":true}'):
    """Edit the event at from_seq and recompute every later hash with the keys in keymap (attacker holds them)."""
    prev, last_kid = GENESIS_HASH, None
    for r in s.execute(text(SQL_ROWS), {"o": org}).all():
        e = _entity(r, prev)
        if r.seq == from_seq:
            e.details = new_details
        h = compute_event_hash_keyed(e, r.hash_key_id, keymap[r.hash_key_id])
        s.execute(text("UPDATE enterprise_audit_events SET details=:d, prev_hash=:p, event_hash=:h WHERE id=:i"),
                  {"d": e.details, "p": prev, "h": h, "i": r.id})
        prev, last_kid = h, r.hash_key_id
    head = _load_head(s, org)
    head.event_hash = prev
    seal_head(head, last_kid, keymap[last_kid], head.keyed_since_seq)


# ------------------------------------------------------------------------------------------- V6-13: key boundaries
def test_boundary_is_recorded_once_per_key_and_legit_rotation_verifies(env, keys):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 3)
    assert boundaries(Session, ids["a"]) == {"k1": 1}
    keys(K2, "k2", PREV_K1)
    add_events(Session, ids["a"], 2)
    keys(K3, "k3", f"{PREV_K1},k2:{K2}")
    add_events(Session, ids["a"], 2)
    assert boundaries(Session, ids["a"]) == {"k1": 1, "k2": 4, "k3": 6}
    res = verify(Session, ids["a"])
    assert res["valid"] is True and res["checked"] == 7
    assert [(s["key_id"], s["from_seq"], s["to_seq"]) for s in res["segments"]] == [("k1", 1, 3), ("k2", 4, 5), ("k3", 6, 7)]


def test_v613_truncate_tail_and_resign_with_retired_key_is_detected(env, keys):
    _, ids, _, Session = env
    two_key_chain(Session, ids["a"], keys)
    assert verify(Session, ids["a"])["valid"] is True
    k1 = K1.encode()
    # chain + head forged consistently with the RETIRED key: before V6-13 this verified (key ids were only ordered
    # within the surviving rows, and all surviving rows were k1)
    res = attack(Session, ids["a"], lambda s: truncate_and_resign(s, ids["a"], 3, "k1", k1, forged=4))
    assert res["valid"] is False and res["reason"] == "boundary_mismatch" and res["first_invalid_seq"] == 4
    # a single forged k1 row at the k2 boundary position
    res = attack(Session, ids["a"], lambda s: truncate_and_resign(s, ids["a"], 3, "k1", k1, forged=1))
    assert res["valid"] is False and res["reason"] == "boundary_mismatch"
    # shorter than the k2 boundary: the boundary points past the head
    res = attack(Session, ids["a"], lambda s: truncate_and_resign(s, ids["a"], 2, "k1", k1, forged=1))
    assert res["valid"] is False and res["reason"] == "boundary_beyond_head"
    # pure truncation to the k1 era with a k1 head seal
    res = attack(Session, ids["a"], lambda s: truncate_and_resign(s, ids["a"], 2, "k1", k1))
    assert res["valid"] is False and res["reason"] == "boundary_beyond_head"
    assert verify(Session, ids["a"])["valid"] is True            # rollbacks restored the genuine chain


def test_v613_forged_boundary_without_the_new_key_is_rejected(env, keys):
    _, ids, _, Session = env
    two_key_chain(Session, ids["a"], keys)

    def move_boundary(s):          # attacker (old key only) cannot re-MAC the k2 boundary
        s.execute(text("UPDATE enterprise_audit_key_boundaries SET from_seq = 3 WHERE organization_id=:o AND key_id='k2'"),
                  {"o": ids["a"]})
    res = attack(Session, ids["a"], move_boundary)
    assert res["valid"] is False and res["reason"] == "boundary_invalid"

    def corrupt_mac(s):
        s.execute(text("UPDATE enterprise_audit_key_boundaries SET mac = :m WHERE organization_id=:o AND key_id='k1'"),
                  {"o": ids["a"], "m": "0" * 64})
    assert attack(Session, ids["a"], corrupt_mac)["reason"] == "boundary_invalid"


def test_v613_deleted_boundary_is_caught_in_strict_mode_and_by_anchors(env, keys, monkeypatch, tmp_path):
    _, ids, _, Session = env
    monkeypatch.setattr(settings, "audit_require_key_boundaries", True)
    two_key_chain(Session, ids["a"], keys)
    ctx = _anchor_ctx(monkeypatch, tmp_path)
    assert anchor_all_audit_heads(Session, ctx)["anchored"] >= 1

    def delete_k2_boundary(s):
        s.execute(text("DELETE FROM enterprise_audit_key_boundaries WHERE organization_id=:o AND key_id='k2'"), {"o": ids["a"]})
    res = attack(Session, ids["a"], delete_k2_boundary)
    assert res["valid"] is False and res["reason"] == "boundary_missing" and res["first_invalid_seq"] == 4

    def delete_boundary_and_forge_tail(s):    # relaxed config: boundary deleted AND tail re-signed with the old key
        delete_k2_boundary(s)
        truncate_and_resign(s, ids["a"], 3, "k1", K1.encode(), forged=4)
    monkeypatch.setattr(settings, "audit_require_key_boundaries", False)
    res = attack(Session, ids["a"], delete_boundary_and_forge_tail)
    assert res["valid"] is True                                    # the chain alone cannot see it (documented)...
    res = attack(Session, ids["a"], delete_boundary_and_forge_tail, anchors=ctx)
    assert res["valid"] is False and res["reason"] == "rewritten_below_anchor"   # ...the external anchor does


def test_upgrade_path_existing_chain_without_boundaries_stays_valid_then_backfills(env, keys, monkeypatch):
    _, ids, _, Session = env
    two_key_chain(Session, ids["a"], keys)
    db = Session()                      # simulate a chain written before migration 0037: no boundary rows at all
    db.execute(text("DELETE FROM enterprise_audit_key_boundaries"))
    db.commit()
    db.close()
    assert boundaries(Session, ids["a"]) == {}
    res = verify(Session, ids["a"])     # relaxed environment: existing rows remain valid
    assert res["valid"] is True and res["checked"] == 6
    monkeypatch.setattr(settings, "audit_require_key_boundaries", True)          # strict: boundaries required
    res = verify(Session, ids["a"])
    assert res["valid"] is False and res["reason"] == "boundary_missing" and res["first_invalid_seq"] == 1
    db = Session()
    out = seal_org(db, ids["a"])
    db.close()
    assert out["sealed"] is True and out["reason"] == "already_sealed" and out["boundaries_written"] == 2
    assert boundaries(Session, ids["a"]) == {"k1": 1, "k2": 4}
    assert verify(Session, ids["a"])["valid"] is True
    db = Session()
    assert "boundaries_written" not in seal_org(db, ids["a"])                    # idempotent
    db.close()


def test_upgrade_path_rotation_after_upgrade_with_old_key_missing_boundary(env, keys, monkeypatch):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 2)
    db = Session()
    db.execute(text("DELETE FROM enterprise_audit_key_boundaries"))
    db.commit()
    db.close()                                                    # pre-0037 chain
    keys(K2, "k2", PREV_K1)
    add_events(Session, ids["a"], 2)                       # first k2 append writes only the k2 boundary
    assert boundaries(Session, ids["a"]) == {"k2": 3}
    assert verify(Session, ids["a"])["valid"] is True      # relaxed
    monkeypatch.setattr(settings, "audit_require_key_boundaries", True)
    assert verify(Session, ids["a"])["reason"] == "boundary_missing"
    db = Session()
    seal_org(db, ids["a"])
    db.close()
    assert boundaries(Session, ids["a"]) == {"k1": 1, "k2": 3} and verify(Session, ids["a"])["valid"] is True


def test_legacy_then_keyed_chain_records_the_first_keyed_boundary_even_after_seal(env, keys, monkeypatch):
    _, ids, _, Session = env
    add_events(Session, ids["a"], 2)                       # legacy rows
    keys(K1, "k1")
    db = Session()
    assert seal_org(db, ids["a"])["sealed"] is True        # legacy-only chain: keyed_since = 3
    db.close()
    assert boundaries(Session, ids["a"]) == {}
    add_events(Session, ids["a"], 2)
    assert boundaries(Session, ids["a"]) == {"k1": 3}
    monkeypatch.setattr(settings, "audit_require_key_boundaries", True)
    assert verify(Session, ids["a"])["valid"] is True


def test_boundaries_required_default_follows_environment(monkeypatch):
    from app.enterprise_core import audit_key_boundaries_required
    monkeypatch.setattr(settings, "audit_require_key_boundaries", None)
    monkeypatch.setattr(settings, "environment", "production")
    assert audit_key_boundaries_required() is True
    monkeypatch.setattr(settings, "environment", "test")
    assert audit_key_boundaries_required() is False
    monkeypatch.setattr(settings, "audit_require_key_boundaries", True)
    assert audit_key_boundaries_required() is True


def test_boundary_with_unavailable_key_fails_closed(env, keys):
    _, ids, _, Session = env
    two_key_chain(Session, ids["a"], keys)
    keys(K2, "k2")                                          # k1 dropped from the ring
    res = verify(Session, ids["a"])
    assert res["valid"] is False and res["reason"] == "key_unavailable"


# ------------------------------------------------------------------------------------------------------ anchoring
def _anchor_ctx(monkeypatch, tmp_path, **over):
    d = tmp_path / "anchors"
    for name, value in {"audit_anchor_dir": str(d), "audit_anchor_key": AK, "audit_anchor_key_id": "a1",
                        "audit_anchor_previous_keys": "", "audit_anchor_webhook_url": "", **over}.items():
        monkeypatch.setattr(settings, name, value)
    return anchor_context()


def test_anchor_job_writes_signed_write_once_anchors(env, keys, monkeypatch, tmp_path):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 3)                         # org b stays empty
    ctx = _anchor_ctx(monkeypatch, tmp_path)
    pub0 = val("aurora_audit_anchors_published_total")
    out = anchor_all_audit_heads(Session, ctx, now=lambda: 1234.0)
    assert out["anchored"] == 1 and out["failed"] == 0
    assert val("aurora_audit_anchor_last_success_timestamp_seconds") == 1234.0
    assert val("aurora_audit_anchors_published_total") == pub0 + 1
    files = sorted((tmp_path / "anchors").rglob("*.json"))
    assert [f.name for f in files] == ["000000000003.json"] and files[0].parent.name == f"org-{ids['a']:010d}"
    doc = json.loads(files[0].read_text())
    db = Session()
    head = _load_head(db, ids["a"])
    db.close()
    assert (doc["organization_id"], doc["seq"], doc["head_hash"], doc["head_mac"], doc["head_key_id"]) == (
        ids["a"], 3, head.event_hash, head.head_mac, "k1")
    assert doc["anchor_key_id"] == "a1" and doc["anchored_at"].endswith("Z")
    assert anchor_problem(doc, ctx.ring, ids["a"]) is None
    assert not (files[0].stat().st_mode & stat.S_IWUSR)                                          # read-only marker
    assert AK not in files[0].read_text() and K1 not in files[0].read_text()                     # no key material
    # idempotent: unchanged head -> nothing new; new events -> a second anchor
    assert anchor_all_audit_heads(Session, ctx)["unchanged"] == 1
    add_events(Session, ids["a"], 2)
    assert anchor_all_audit_heads(Session, ctx)["anchored"] == 1
    assert len(list((tmp_path / "anchors").rglob("*.json"))) == 2
    db = Session()
    assert apply_anchor_check(db, ids["a"], ctx, verify_audit_chain(db, ids["a"]))["anchors"]["anchors_checked"] == 2
    db.close()


def test_file_sink_is_write_once(tmp_path, monkeypatch):
    ctx = _anchor_ctx(monkeypatch, tmp_path)
    key_id, key = ctx.ring.current()
    a = build_anchor(7, 5, "a" * 64, None, None, key_id, key)
    assert ctx.sink.publish(a) == "written"
    assert ctx.sink.publish(a) == "exists"
    with pytest.raises(AnchorConflict):
        ctx.sink.publish(build_anchor(7, 5, "b" * 64, None, None, key_id, key))      # same seq, different head
    assert ctx.sink.read_latest(7, 10)[0]["head_hash"] == "a" * 64                   # original untouched
    assert ctx.sink.read_latest(8, 10) == []


def test_truncation_below_last_anchor_is_detected(env, keys, monkeypatch, tmp_path):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 4)
    ctx = _anchor_ctx(monkeypatch, tmp_path)
    anchor_all_audit_heads(Session, ctx)
    add_events(Session, ids["a"], 2)                                 # head 6, latest anchor at 4
    db = Session()
    assert apply_anchor_check(db, ids["a"], ctx, verify_audit_chain(db, ids["a"]))["valid"]
    db.close()
    # attacker WITH the live key truncates to seq 2 and re-seals the head: internally a perfect chain
    res = attack(Session, ids["a"], lambda s: truncate_and_resign(s, ids["a"], 2, "k1", K1.encode()))
    assert res["valid"] is True
    res = attack(Session, ids["a"], lambda s: truncate_and_resign(s, ids["a"], 2, "k1", K1.encode()), anchors=ctx)
    assert res["valid"] is False and res["reason"] == "truncated_below_anchor" and res["first_invalid_seq"] == 3
    # truncation ABOVE the last anchor is not seen by anchors (documented residual window)
    res = attack(Session, ids["a"], lambda s: truncate_and_resign(s, ids["a"], 5, "k1", K1.encode()), anchors=ctx)
    assert res["valid"] is True


def test_rewrite_below_last_anchor_is_detected(env, keys, monkeypatch, tmp_path):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 5)
    ctx = _anchor_ctx(monkeypatch, tmp_path)
    anchor_all_audit_heads(Session, ctx)
    add_events(Session, ids["a"], 1)
    res = attack(Session, ids["a"], lambda s: rewrite_from(s, ids["a"], 2, {"k1": K1.encode()}))
    assert res["valid"] is True                                      # keyed attacker, whole chain + head recomputed
    res = attack(Session, ids["a"], lambda s: rewrite_from(s, ids["a"], 2, {"k1": K1.encode()}), anchors=ctx)
    assert res["valid"] is False and res["reason"] == "rewritten_below_anchor" and res["first_invalid_seq"] == 5


def test_anchor_documents_are_authenticated(env, keys, monkeypatch, tmp_path):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 2)
    ctx = _anchor_ctx(monkeypatch, tmp_path)
    anchor_all_audit_heads(Session, ctx)
    f = next((tmp_path / "anchors").rglob("*.json"))
    doc = json.loads(f.read_text())
    db = Session()
    try:
        forged = dict(doc, head_hash="c" * 64)                       # attacker edits the anchor but cannot re-sign
        f.chmod(0o666)
        f.write_text(json.dumps(forged))
        assert verify_against_anchors(db, ids["a"], ctx)["reason"] == "anchor_signature_invalid"
        f.write_text("{not json")
        assert verify_against_anchors(db, ids["a"], ctx)["reason"] == "anchor_unreadable"
        f.write_text(json.dumps(doc))
        assert verify_against_anchors(db, ids["a"], ctx)["valid"] is True
        other = AnchorContext(ctx.sink, build_keyring("y" * 40, "a1", ""))   # wrong anchoring key
        assert verify_against_anchors(db, ids["a"], other)["reason"] == "anchor_signature_invalid"
        unknown = AnchorContext(ctx.sink, build_keyring("y" * 40, "other", ""))
        assert verify_against_anchors(db, ids["a"], unknown)["reason"] == "anchor_key_unavailable"
        assert anchor_problem(doc, ctx.ring, organization_id=ids["b"]) == "anchor_invalid"   # replayed to another org
    finally:
        db.close()


def test_sweep_reports_anchor_violation_as_invalid_and_anchor_job_refuses_to_anchor_it(env, keys, monkeypatch, tmp_path, caplog):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 4)
    ctx = _anchor_ctx(monkeypatch, tmp_path)
    anchor_all_audit_heads(Session, ctx)
    # persist a rewrite of the chain by a keyed attacker
    attack(Session, ids["a"], lambda s: rewrite_from(s, ids["a"], 2, {"k1": K1.encode()}), commit=True)
    assert verify(Session, ids["a"])["valid"] is True
    inv0 = val("aurora_audit_chain_verifications_total", {"result": "invalid"})
    fail0 = val("aurora_audit_anchor_failures_total", {"reason": "chain_invalid"})
    with caplog.at_level("ERROR", logger="ai_business_os.integrity"):
        out = jobs.verify_all_audit_chains(Session)
    assert out["invalid"] == 1 and val("aurora_audit_chain_invalid_orgs") == 1
    assert val("aurora_audit_chain_verifications_total", {"result": "invalid"}) == inv0 + 1
    assert any(r.event == "audit_chain_invalid" and r.reason == "rewritten_below_anchor" for r in integ(caplog))
    ok_before = val("aurora_audit_anchor_last_success_timestamp_seconds")
    out = anchor_all_audit_heads(Session, ctx, now=lambda: 9e9)
    assert out["failed"] == 1 and out["anchored"] == 0
    assert val("aurora_audit_anchor_failures_total", {"reason": "chain_invalid"}) == fail0 + 1
    assert val("aurora_audit_anchor_last_success_timestamp_seconds") == ok_before      # no silent success
    assert len(list((tmp_path / "anchors").rglob("*.json"))) == 1                       # forged head NOT anchored


def test_sink_failure_is_a_metric_and_never_a_silent_success(env, keys, monkeypatch, tmp_path, caplog):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 2)
    ctx = _anchor_ctx(monkeypatch, tmp_path)

    def disk_full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr("app.audit_anchor.tempfile.mkstemp", disk_full)     # the sink is readable, every write fails
    f0 = val("aurora_audit_anchor_failures_total", {"reason": "sink_error"})
    before = val("aurora_audit_anchor_last_success_timestamp_seconds")
    with caplog.at_level("ERROR", logger="ai_business_os.integrity"):
        out = anchor_all_audit_heads(Session, ctx, now=lambda: 9e9)
    assert out["failed"] == 1 and out["anchored"] == 0
    assert val("aurora_audit_anchor_failures_total", {"reason": "sink_error"}) == f0 + 1
    assert val("aurora_audit_anchor_last_success_timestamp_seconds") == before
    assert any(r.event == "audit_anchor_failed" and r.reason == "sink_error" for r in integ(caplog))
    assert AK not in caplog.text


def test_unusable_sink_root_never_anchors_and_never_reports_success(env, keys, monkeypatch, tmp_path):
    """The sink root is a FILE. POSIX refuses the read (anchor_unreadable), Windows the write: both must fail loudly."""
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 2)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    before = val("aurora_audit_anchor_last_success_timestamp_seconds")
    out = anchor_all_audit_heads(Session, _anchor_ctx(monkeypatch, tmp_path, audit_anchor_dir=str(blocker)), now=lambda: 9e9)
    assert out["failed"] >= 1 and out["anchored"] == 0
    assert val("aurora_audit_anchor_last_success_timestamp_seconds") == before


def test_anchor_job_without_configuration_fails_loudly(env, monkeypatch):
    _, ids, _, Session = env
    for name in ("audit_anchor_dir", "audit_anchor_webhook_url", "audit_anchor_key"):
        monkeypatch.setattr(settings, name, "")
    c0 = val("aurora_audit_anchor_failures_total", {"reason": "config"})
    assert anchor_all_audit_heads(Session)["failed"] == 1
    assert val("aurora_audit_anchor_failures_total", {"reason": "config"}) == c0 + 1


def test_sweep_with_inconsistent_anchor_config_is_unverifiable_not_valid(env, keys, monkeypatch, tmp_path):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 1)
    monkeypatch.setattr(settings, "audit_anchor_dir", str(tmp_path / "a"))
    monkeypatch.setattr(settings, "audit_anchor_key", "")            # sink without an anchoring key
    out = jobs.verify_all_audit_chains(Session)
    assert out["error"] == 1 and out["valid"] == 0 and val("aurora_audit_chain_unverifiable_orgs") == 1


def test_webhook_adapter_success_http_error_and_network_error():
    class Resp:
        def __init__(self, status):
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    seen = {}

    def ok(req, timeout):
        seen["body"], seen["timeout"], seen["method"] = json.loads(req.data), timeout, req.get_method()
        return Resp(204)
    a = build_anchor(1, 2, "d" * 64, None, None, "a1", AK.encode())
    assert WebhookAnchorSink("https://anchors.example.test/hook", 3, opener=ok).publish(a) == "sent"
    assert seen["body"]["sig"] == a["sig"] and seen["timeout"] == 3 and seen["method"] == "POST"

    def http500(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, None)

    def down(req, timeout):
        raise urllib.error.URLError("refused")
    with pytest.raises(AnchorSinkError, match="HTTP 500"):
        WebhookAnchorSink("https://x.example.test", opener=http500).publish(a)
    with pytest.raises(AnchorSinkError, match="unreachable"):
        WebhookAnchorSink("https://x.example.test", opener=down).publish(a)
    with pytest.raises(AnchorSinkError):
        WebhookAnchorSink("ftp://x")
    assert WebhookAnchorSink("https://x.example.test", opener=ok).read_latest(1, 5) is None   # publish-only


def test_multi_sink_attempts_all_and_reports_any_failure(tmp_path):
    f = FileAnchorSink(str(tmp_path / "a"))

    def down(req, timeout):
        raise urllib.error.URLError("refused")
    multi = MultiAnchorSink([WebhookAnchorSink("https://x.example.test", opener=down), f])
    a = build_anchor(1, 2, "d" * 64, None, None, "a1", AK.encode())
    with pytest.raises(AnchorSinkError, match="webhook"):
        multi.publish(a)
    assert f.read_latest(1, 5)[0]["seq"] == 2                         # the file sink still got it
    assert multi.read_latest(1, 5)[0]["seq"] == 2                     # reads from the first readable sink


def test_webhook_is_disabled_by_default_and_file_only_context(tmp_path, monkeypatch):
    assert settings.audit_anchor_webhook_url == "" and settings.audit_anchor_interval_seconds == 0
    ctx = _anchor_ctx(monkeypatch, tmp_path)
    assert isinstance(ctx.sink, FileAnchorSink)
    ctx = _anchor_ctx(monkeypatch, tmp_path, audit_anchor_webhook_url="https://x.example.test/h")
    assert isinstance(ctx.sink, MultiAnchorSink)


# ---------------------------------------------------------------------------------------------- strict-env config
GOOD = dict(environment="production", audit_anchor_interval_seconds=900, audit_anchor_dir="/mnt/worm/anchors",
            audit_anchor_key=AK, audit_anchor_key_id="a1", audit_anchor_previous_keys="", audit_anchor_webhook_url="",
            audit_hmac_key=K1, jwt_secret="j" * 40, bootstrap_token="b" * 40)


def _cfg(monkeypatch, **over):
    for k, v in {**GOOD, **over}.items():
        monkeypatch.setattr(settings, k, v)
    return audit_anchor_problems(settings)


def test_strict_environment_requires_anchoring_configuration(monkeypatch):
    assert _cfg(monkeypatch) == []
    assert any("INTERVAL" in p for p in _cfg(monkeypatch, audit_anchor_interval_seconds=0))
    assert any("AUDIT_ANCHOR_DIR" in p for p in _cfg(monkeypatch, audit_anchor_dir=""))
    assert any("AUDIT_ANCHOR_KEY is required" in p for p in _cfg(monkeypatch, audit_anchor_key=""))
    assert any("at least" in p for p in _cfg(monkeypatch, audit_anchor_key="short"))
    assert any("must differ" in p for p in _cfg(monkeypatch, audit_anchor_key=K1))
    assert any("https" in p for p in _cfg(monkeypatch, audit_anchor_webhook_url="http://collector.example.test/x"))
    assert _cfg(monkeypatch, audit_anchor_webhook_url="https://collector.example.test/x") == []
    assert any("PREVIOUS" in p for p in _cfg(monkeypatch, audit_anchor_previous_keys="bad"))
    assert all(AK not in p for p in _cfg(monkeypatch, audit_anchor_key_id="!"))                # no key material
    for env_name in ("staging", "prod", "", "live"):                                          # unknown = strict
        assert _cfg(monkeypatch, environment=env_name, audit_anchor_interval_seconds=0) != []


def test_relaxed_environment_is_off_by_default_but_checked_when_enabled(monkeypatch):
    assert _cfg(monkeypatch, environment="development", audit_anchor_interval_seconds=0, audit_anchor_dir="",
                audit_anchor_key="") == []
    assert _cfg(monkeypatch, environment="test", audit_anchor_dir="", audit_anchor_key="") != []
    assert _cfg(monkeypatch, environment="test", audit_anchor_key="short-but-ok-in-dev",
                audit_anchor_dir="/tmp/a") == []


def test_worker_refuses_to_start_in_strict_env_without_anchoring(monkeypatch):
    import distributed_worker as dw
    _cfg(monkeypatch, audit_anchor_interval_seconds=0)
    monkeypatch.setattr(settings, "audit_verify_interval_seconds", 900)
    monkeypatch.setattr(settings, "rls_recheck_interval_seconds", 300)
    with pytest.raises(RuntimeError, match="AUDIT_ANCHOR_INTERVAL_SECONDS"):
        dw.start_integrity_jobs()
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "audit_anchor_interval_seconds", 0)
    monkeypatch.setattr(settings, "audit_verify_interval_seconds", 0)
    monkeypatch.setattr(settings, "rls_recheck_interval_seconds", 0)
    assert dw.start_integrity_jobs() is None


def test_scheduler_runs_the_anchor_job_only_when_enabled(monkeypatch):
    calls = []
    monkeypatch.setattr(jobs, "anchor_all_audit_heads", lambda f: calls.append("anchor") or {})
    jobs.run_integrity_jobs(None, None, lambda: False, audit_interval=0, rls_interval=0)
    assert calls == []
    n = {"i": 0}

    def should_stop():
        n["i"] += 1
        return n["i"] > 2
    jobs.run_integrity_jobs(None, None, should_stop, audit_interval=0, rls_interval=0, anchor_interval=5,
                            sleep=lambda s: None, clock=lambda c=iter(range(100)): next(c))
    assert calls == ["anchor"]
