"""Fixes for the backend findings of docs/03-validation/increment-reviews/INCREMENT_4_6_REVIEW.md (V6-01, 02, 05, 06, 07, 11, 12, 13, 14).

`env`-based tests run on SQLite and (TEST_DATABASE_URL) PostgreSQL; PostgreSQL-only tests skip on SQLite.
"""
import threading
import time

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session as SASession, sessionmaker

import app.enterprise_core as ec
import app.integrity_jobs as jobs
from app.audit_seal import seal_org
from app.config import settings
from app.enterprise_core import (
    RELAY_MAX_ATTEMPTS, _is_transient_publish_error, append_audit_event, audit_sealing_required,
    relay_outbox_events_once, set_rls_org, verify_audit_chain,
)
from app.kernel_stores import KernelStores, write_tenant_kill
from app.models import EnterpriseAuditEvent, EnterpriseAuditHead, OutboxEvent
from tests.test_audit_integrity_increment6 import (  # noqa: F401  (fixtures + helpers)
    K1, K2, _rewrite_chain_with_unkeyed_hashes, add_events, keys, verify,
)
from tests.test_enterprise_core import env  # noqa: F401
from tests.test_increment4_findings import PoisonRedis, _enqueue
from tests.test_kernel_integration import kenv  # noqa: F401
from tests.test_persistence_increment4 import role_env  # noqa: F401


def _tamper(Session, fn, org, **verify_kw):
    """Run `fn(conn)` as a DB-only attacker (superuser, append-only trigger bypassed) inside a transaction that is
    ALWAYS rolled back, verify through the same connection, return the verdict."""
    engine = Session.kw["bind"]
    with engine.connect() as conn:
        tx = conn.begin()
        try:
            if engine.dialect.name == "postgresql":
                conn.execute(text("SET LOCAL session_replication_role = replica"))
            fn(conn)
            with SASession(bind=conn) as s:
                return verify_audit_chain(s, org, **verify_kw)
        finally:
            tx.rollback()


def _downgrade_everything(conn, org, strip_head_seal):
    """Reviewer's case A: rewrite EVERY row as legacy, recompute plain SHA-256, fix the head hash."""
    _rewrite_chain_with_unkeyed_hashes(conn, org, 3, '{"forged":true}')
    conn.execute(text("UPDATE enterprise_audit_events SET hash_alg=NULL, hash_key_id=NULL WHERE organization_id=:o"),
                 {"o": org})
    if strip_head_seal:
        conn.execute(text("UPDATE enterprise_audit_heads SET head_mac=NULL, head_key_id=NULL, keyed_since_seq=NULL "
                          "WHERE organization_id=:o"), {"o": org})


# ------------------------------------------------------------------------------------------------ V6-01 / V6-02
def test_v601_case_a_downgrade_of_whole_chain_to_legacy_is_detected(env, keys):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 5)
    assert verify(Session, ids["a"])["valid"] is True and verify(Session, ids["a"])["sealed"] is True
    # attacker leaves the head seal columns alone (cannot forge them): the sealed head no longer matches / floor violated
    res = _tamper(Session, lambda c: _downgrade_everything(c, ids["a"], False), ids["a"])
    assert res["valid"] is False and res["reason"] in ("head_mac_invalid", "downgrade")
    # attacker also strips the seal: in strict mode (production default) an unsealed head with events is invalid
    res = _tamper(Session, lambda c: _downgrade_everything(c, ids["a"], True), ids["a"], require_sealed=True)
    assert res["valid"] is False and res["reason"] == "head_unsealed"
    assert verify(Session, ids["a"])["valid"] is True                      # rollback restored the genuine chain


def test_v601_floor_rejects_legacy_rows_even_when_head_seal_is_genuine(env, keys):
    """Only the floor is under test: the seal itself stays valid (we re-seal with the real key, i.e. WITH key), but a legacy
    row at/after keyed_since_seq is still refused."""
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 3)
    db = Session()
    row = db.query(EnterpriseAuditEvent).filter_by(organization_id=ids["a"], seq=3).one()
    head = db.query(EnterpriseAuditHead).filter_by(organization_id=ids["a"]).one()
    assert head.keyed_since_seq == 1 and head.head_mac and head.head_key_id == "k1"
    db.close()

    def legacy_tail(conn):          # event 3 re-hashed as LEGACY; head follows and is re-sealed with the real key
        r = conn.execute(text("SELECT * FROM enterprise_audit_events WHERE organization_id=:o AND seq=3"),
                         {"o": ids["a"]}).mappings().one()
        e = EnterpriseAuditEvent(**{k: r[k] for k in ("id", "organization_id", "seq", "actor_user_id", "action",
                                                       "target_type", "target_id", "details", "correlation_id",
                                                       "occurred_at", "prev_hash")})
        if isinstance(e.occurred_at, str):
            from datetime import datetime
            e.occurred_at = datetime.fromisoformat(e.occurred_at)
        h = ec.compute_event_hash(e)
        conn.execute(text("UPDATE enterprise_audit_events SET hash_alg=NULL, hash_key_id=NULL, event_hash=:h WHERE id=:i"),
                     {"h": h, "i": e.id})
        mac = ec.compute_head_mac(ids["a"], 3, h, "k1", K1.encode(), 1)
        conn.execute(text("UPDATE enterprise_audit_heads SET event_hash=:h, head_mac=:m WHERE organization_id=:o"),
                     {"h": h, "m": mac, "o": ids["a"]})
    res = _tamper(Session, legacy_tail, ids["a"])
    assert res["valid"] is False and res["reason"] == "downgrade" and res["first_invalid_seq"] == 3


def test_v602_head_truncation_and_head_rewrite_detected_when_sealed(env, keys):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 5)

    def truncate_and_rewrite_head(conn):
        conn.execute(text("DELETE FROM enterprise_audit_events WHERE organization_id=:o AND seq>3"), {"o": ids["a"]})
        h = conn.execute(text("SELECT event_hash FROM enterprise_audit_events WHERE organization_id=:o AND seq=3"),
                         {"o": ids["a"]}).scalar()
        conn.execute(text("UPDATE enterprise_audit_heads SET seq=3, event_hash=:h WHERE organization_id=:o"),
                     {"h": h, "o": ids["a"]})
    res = _tamper(Session, truncate_and_rewrite_head, ids["a"])
    assert res["valid"] is False and res["reason"] == "head_mac_invalid"
    assert verify(Session, ids["a"])["valid"] is True


def test_v602_head_seal_missing_invalid_unsealed_and_key_unavailable(env, keys):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 2)
    res = _tamper(Session, lambda c: c.execute(text("UPDATE enterprise_audit_heads SET head_mac=:m"), {"m": "0" * 64}),
                  ids["a"])
    assert res["valid"] is False and res["reason"] == "head_mac_invalid"
    res = _tamper(Session, lambda c: c.execute(text("UPDATE enterprise_audit_heads SET head_mac=NULL, head_key_id=NULL, "
                                                    "keyed_since_seq=NULL")), ids["a"], require_sealed=True)
    assert res["reason"] == "head_unsealed"
    keys(K2, "k2")                                           # k1 unknown now: seal cannot be checked, fail closed
    assert verify(Session, ids["a"])["reason"] == "key_unavailable"


def test_v602_whole_chain_deletion_is_only_visible_through_anchor_metrics(env, keys):
    """Documented limit: deleting events AND head verifies 'valid' (nothing in the DB remembers the org had a chain).
    The sweep exports the totals + an anchor digest so an external monitor can see the drop."""
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 4)
    before = jobs.verify_all_audit_chains(Session)
    assert before["events_total"] == 4 and before["valid"] == 2 and before["invalid"] == 0

    def wipe(conn):
        conn.execute(text("DELETE FROM enterprise_audit_events WHERE organization_id=:o"), {"o": ids["a"]})
        conn.execute(text("DELETE FROM enterprise_audit_heads WHERE organization_id=:o"), {"o": ids["a"]})
    res = _tamper(Session, wipe, ids["a"])
    assert res["valid"] is True and res["checked"] == 0           # undetectable inside the database (documented)
    engine = Session.kw["bind"]
    with engine.connect() as conn:                                # same wipe, committed, then sweep
        tx = conn.begin()
        if engine.dialect.name == "postgresql":
            conn.execute(text("SET LOCAL session_replication_role = replica"))
        wipe(conn)
        sf = sessionmaker(bind=conn, autoflush=False, expire_on_commit=False)
        after = jobs.verify_all_audit_chains(sf)
        tx.rollback()
    assert after["events_total"] == 0 < before["events_total"] and after["anchor"] != before["anchor"]
    from tests.test_audit_integrity_increment6 import val
    assert val("aurora_audit_chain_events") == 0


def test_v601_seal_tool_legacy_chain_and_pre_0031_keyed_chain(env, keys):
    _, ids, _, Session = env
    add_events(Session, ids["a"], 3)                                  # legacy chain, no key
    keys(K1, "k1")
    assert verify(Session, ids["a"], ) ["valid"] is True            # non-strict test env: unsealed head tolerated
    res = _tamper(Session, lambda c: None, ids["a"], require_sealed=True)
    assert res["reason"] == "head_unsealed"
    db = Session()
    out = seal_org(db, ids["a"])
    db.close()
    assert out == {"organization_id": ids["a"], "sealed": True, "keyed_since_seq": 4}
    assert verify(Session, ids["a"])["valid"] is True
    add_events(Session, ids["a"], 2)                                  # keyed appends keep the floor and re-seal
    res = verify(Session, ids["a"])
    assert res["valid"] and res["keyed_since_seq"] == 4 and res["checked"] == 5
    assert [s["alg"] for s in res["segments"]] == ["sha256", "hmac-sha256"]
    # an increment-6 chain (keyed rows, head written before 0031: NULL seal) is sealed at its first keyed seq
    add_events(Session, ids["b"], 3)
    db = Session()
    db.execute(text("UPDATE enterprise_audit_heads SET head_mac=NULL, head_key_id=NULL, keyed_since_seq=NULL "
                    "WHERE organization_id=:o"), {"o": ids["b"]})
    db.commit()
    assert seal_org(db, ids["b"])["keyed_since_seq"] == 1
    assert seal_org(db, ids["b"])["reason"] == "already_sealed"
    db.close()
    # a chain that does not verify is never sealed
    db = Session()
    assert seal_org(db, 99999)["reason"] == "no_events"
    db.close()


def test_sealing_required_defaults(monkeypatch):
    monkeypatch.setattr(settings, "audit_require_sealed_heads", None)
    monkeypatch.setattr(settings, "environment", "production")
    assert audit_sealing_required() is True
    monkeypatch.setattr(settings, "environment", "test")
    assert audit_sealing_required() is False
    monkeypatch.setattr(settings, "audit_require_sealed_heads", True)
    assert audit_sealing_required() is True


# ------------------------------------------------------------------------------------------------ V6-11
def test_v611_non_ascii_or_malformed_event_hash_is_invalid_not_an_exception(env, keys):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 2)
    for bad in ("é" * 64, "A" * 64, "zz"):
        res = _tamper(Session, lambda c, b=bad: c.execute(
            text("UPDATE enterprise_audit_events SET event_hash=:h WHERE organization_id=:o AND seq=2"),
            {"h": b, "o": ids["a"]}), ids["a"])
        assert res["valid"] is False and res["first_invalid_seq"] == 2 and res["reason"] == "malformed_hash"
    res = _tamper(Session, lambda c: c.execute(
        text("UPDATE enterprise_audit_heads SET head_mac=:m"), {"m": "é" * 64}), ids["a"])
    assert res["valid"] is False and res["reason"] == "head_mac_invalid"


# ------------------------------------------------------------------------------------------------ V6-12
def test_v612_append_during_verification_is_not_a_false_head_mismatch(env, keys, monkeypatch):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 3)
    real = ec._load_head
    calls = {"n": 0}

    def load_then_append(db, org):
        head = real(db, org)
        calls["n"] += 1
        if calls["n"] == 1:                   # another writer commits event 4 right after the head was read
            add_events(Session, org, 1)
        return head
    monkeypatch.setattr(ec, "_load_head", load_then_append)
    db = Session()
    res = verify_audit_chain(db, ids["a"])
    db.close()
    assert res["valid"] is True and res["checked"] in (3, 4), res
    monkeypatch.setattr(ec, "_load_head", real)
    assert verify(Session, ids["a"])["checked"] == 4


def test_v612_events_beyond_head_without_head_move_are_still_a_mismatch(env, keys):
    _, ids, _, Session = env
    add_events(Session, ids["a"], 3)                                   # legacy, unsealed head
    res = _tamper(Session, lambda c: c.execute(
        text("UPDATE enterprise_audit_heads SET seq=2, event_hash=(SELECT event_hash FROM enterprise_audit_events "
             "WHERE organization_id=:o AND seq=2) WHERE organization_id=:o"), {"o": ids["a"]}), ids["a"])
    assert res["valid"] is False and res["reason"] == "head_mismatch"


# ------------------------------------------------------------------------------------------------ V6-13
def test_v613_retired_key_cannot_sign_after_a_newer_key(env, keys):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 2)
    keys(K2, "k2", f"k1:{K1}")
    add_events(Session, ids["a"], 2)
    assert verify(Session, ids["a"])["valid"] is True
    keys(K1, "k1", f"k2:{K2}")                                         # attacker/operator signs with the retired key
    add_events(Session, ids["a"], 1)
    res = verify(Session, ids["a"])
    assert res["valid"] is False and res["reason"] == "key_regression" and res["first_invalid_seq"] == 5


# ------------------------------------------------------------------------------------------------ V6-05
def _redis_errors():
    import redis.exceptions as rx
    from redis.sentinel import MasterNotFoundError
    return {
        "MasterNotFoundError": MasterNotFoundError("no master"), "AuthenticationError": rx.AuthenticationError("NOAUTH"),
        "OutOfMemoryError": rx.OutOfMemoryError("OOM"), "NoPermissionError": rx.NoPermissionError("NOPERM"),
        "ReadOnlyError": rx.ReadOnlyError("READONLY"), "BusyLoadingError": rx.BusyLoadingError("LOADING"),
        "ClusterDownError": rx.ClusterDownError("down"), "TryAgainError": rx.TryAgainError("again"),
        "MasterDownError": rx.MasterDownError("md"), "ConnectionError": rx.ConnectionError("c"),
        "TimeoutError": rx.TimeoutError("t"), "ExecAbortError": rx.ExecAbortError("x"),
        "AuthenticationWrongNumberOfArgsError": rx.AuthenticationWrongNumberOfArgsError("a"),
        "RedisError": rx.RedisError("generic"),
    }


@pytest.mark.parametrize("name", sorted(_redis_errors()))
def test_v605_redis_infrastructure_errors_are_transient(name):
    assert _is_transient_publish_error(_redis_errors()[name]) is True


def test_v605_payload_errors_stay_poison():
    import redis.exceptions as rx
    for exc in (rx.DataError("bad type"), rx.ResponseError("WRONGTYPE"), rx.InvalidResponse("x"), ValueError("v"),
                TypeError("t"), KeyError("k")):
        assert _is_transient_publish_error(exc) is False, exc
    assert _is_transient_publish_error(ConnectionResetError()) and _is_transient_publish_error(TimeoutError())


@pytest.mark.parametrize("name", ["MasterNotFoundError", "AuthenticationError", "OutOfMemoryError", "NoPermissionError"])
def test_v605_relay_never_counts_or_dead_letters_during_failover(kenv, name):
    client, ids, h, Session, _, _ = kenv
    db = Session()
    (eid,) = _enqueue(db, ids["a"], 1)
    down = PoisonRedis(fail=True, exc=_redis_errors()[name])
    for _ in range(RELAY_MAX_ATTEMPTS + 3):
        with pytest.raises(type(down.exc)):
            relay_outbox_events_once(db, down)
    db.expire_all()
    row = db.get(OutboxEvent, eid)
    assert row.attempts == 0 and row.dead_lettered_at is None
    assert relay_outbox_events_once(db, PoisonRedis()) == 1
    db.close()


# ------------------------------------------------------------------------------------------------ V6-06 / V6-07
def test_v606_tenant_scoped_session_cannot_delete_or_relabel_global_kill_switch(role_env):
    _, ids, _, _, AppSession, app_engine, owner_engine, _ = role_env
    owner = KernelStores(sessionmaker(bind=owner_engine, expire_on_commit=False))
    owner.kill_switches.set_global(True)
    owner.kill_switches.set_tenant("1", True)
    owner.kill_switches.set_tenant("2", True)
    db = AppSession()
    set_rls_org(db, 1)
    assert sorted(r[0] for r in db.execute(text("SELECT scope||':'||tenant_id FROM kernel_kill_switches"))) == [
        "global:", "tenant:1"]                                           # global readable, tenant 2 invisible
    assert db.execute(text("DELETE FROM kernel_kill_switches WHERE scope='global'")).rowcount == 0
    assert db.execute(text("UPDATE kernel_kill_switches SET scope='tenant', tenant_id='1' "
                           "WHERE scope='global'")).rowcount == 0
    assert db.execute(text("UPDATE kernel_kill_switches SET active=false WHERE scope='global'")).rowcount == 0
    for stmt in ("UPDATE kernel_kill_switches SET scope='global' WHERE tenant_id='1'",
                 "UPDATE kernel_kill_switches SET tenant_id='2' WHERE tenant_id='1'",
                 "INSERT INTO kernel_kill_switches VALUES ('global', '', false, now())",
                 "INSERT INTO kernel_kill_switches VALUES ('tenant', '2', false, now())"):
        with pytest.raises(DBAPIError, match="row-level security"):
            with db.begin_nested():
                db.execute(text(stmt))
    assert db.execute(text("UPDATE kernel_kill_switches SET active=false WHERE tenant_id='1'")).rowcount == 1
    assert db.execute(text("DELETE FROM kernel_kill_switches WHERE tenant_id='1'")).rowcount == 1
    db.commit(); db.close()
    app_stores = KernelStores(sessionmaker(bind=app_engine, expire_on_commit=False))
    assert app_stores.kill_switches.is_global() is True and app_stores.kill_switches.is_tenant("2") is True
    app_stores.kill_switches.set_global(False)                           # system (unscoped) path still works
    assert owner.kill_switches.is_global() is False


def test_v607_allowlists_fail_closed_when_org_unset_but_scoped_store_works(role_env):
    _, ids, _, _, AppSession, app_engine, owner_engine, _ = role_env
    app_stores = KernelStores(sessionmaker(bind=app_engine, expire_on_commit=False))
    app_stores.allowlists.put("1", frozenset({"notes.read"}))
    app_stores.allowlists.put("2", frozenset({"crm.write"}))
    assert app_stores.allowlists.get("1") == {"notes.read"} and app_stores.allowlists.get("3") is None
    db = AppSession()                                                    # a code path that forgot set_rls_org
    assert db.execute(text("SELECT count(*) FROM kernel_tenant_allowlists")).scalar() == 0
    with pytest.raises(DBAPIError, match="row-level security"):
        db.execute(text("INSERT INTO kernel_tenant_allowlists VALUES ('9', '[]', 1, now())"))
    db.rollback()
    set_rls_org(db, 2)
    assert [r[0] for r in db.execute(text("SELECT tenant_id FROM kernel_tenant_allowlists"))] == ["2"]
    db.close()


# ------------------------------------------------------------------------------------------------ V6-14
def test_v614_write_tenant_kill_returns_true_previous_state(env):
    _, ids, _, Session = env
    from app.kernel_stores import metadata
    metadata.create_all(Session.kw["bind"])         # kernel tables are created by migration 0027 only (PostgreSQL)
    db = Session()
    org = str(ids["a"])
    assert write_tenant_kill(db, org, True) is False
    assert write_tenant_kill(db, org, True) is True
    assert write_tenant_kill(db, org, False) is True
    assert write_tenant_kill(db, org, False) is False
    db.commit()
    assert db.execute(text("SELECT count(*) FROM kernel_kill_switches")).scalar() == 1 if db.get_bind().dialect.name == "postgresql" else True
    db.close()


def test_v614_concurrent_puts_serialise_on_the_row_postgres(env):
    _, ids, _, Session = env
    if Session.kw["bind"].dialect.name != "postgresql":
        pytest.skip("row locks are PostgreSQL")
    org = str(ids["a"])
    s1, s2 = Session(), Session()
    assert write_tenant_kill(s1, org, True) is False                    # s1 holds the row lock, not yet committed
    out = {}

    def second():
        out["prev"] = write_tenant_kill(s2, org, False)
        s2.commit()
    t = threading.Thread(target=second)
    t.start()
    time.sleep(1.5)
    assert "prev" not in out                                           # blocked until s1 commits
    s1.commit()
    t.join(20)
    assert out["prev"] is True                                         # saw s1's committed value, not a stale 'off'
    s1.close(); s2.close()


# ------------------------------------------------------------------------------------------------ coordinator follow-ups
def test_v603_strict_environments_require_worker_integrity_jobs(monkeypatch):
    from app.config import integrity_job_problems
    import distributed_worker as dw
    for name, val in (("environment", "production"), ("audit_verify_interval_seconds", 0),
                      ("rls_recheck_interval_seconds", 0)):
        monkeypatch.setattr(settings, name, val)
    assert len(integrity_job_problems(settings)) == 2
    with pytest.raises(RuntimeError, match="integrity jobs are required"):
        dw.start_integrity_jobs()
    monkeypatch.setattr(settings, "audit_verify_interval_seconds", 900)
    monkeypatch.setattr(settings, "rls_recheck_interval_seconds", 300)
    assert integrity_job_problems(settings) == []
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "audit_verify_interval_seconds", 0)
    monkeypatch.setattr(settings, "rls_recheck_interval_seconds", 0)
    assert integrity_job_problems(settings) == [] and dw.start_integrity_jobs() is None


def test_v603_rls_check_last_run_gauge_is_set_on_every_check():
    from tests.test_audit_integrity_increment6 import val
    from app.metrics import record_rls_check
    before = time.time() - 1
    record_rls_check([])
    assert val("aurora_rls_check_last_run_timestamp_seconds") >= before
    record_rls_check([], check_failed=True)
    assert val("aurora_rls_check_last_run_timestamp_seconds") >= before


def test_v616_metrics_bearer_token_optional(monkeypatch):
    from fastapi.testclient import TestClient
    from app.api import app
    c = TestClient(app)
    monkeypatch.setattr(settings, "metrics_bearer_token", "")
    assert c.get("/metrics").status_code == 200
    monkeypatch.setattr(settings, "metrics_bearer_token", "s3cret-token-value")
    assert c.get("/metrics").status_code == 401
    assert c.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
    r = c.get("/metrics", headers={"Authorization": "Bearer s3cret-token-value"})
    assert r.status_code == 200 and "aurora_" in r.text


def test_v618_scram_verifier_helper_format():
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location("scram_verifier", pathlib.Path(__file__).parents[1] / "db" / "scram_verifier.py")
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    v = mod.verifier("a" * 24)
    assert v.startswith("SCRAM-SHA-256$4096:") and v.count("$") == 2 and v.count(":") == 2
