"""Increment 6: keyed (HMAC) audit chain, scheduled chain verification, periodic RLS re-check, tool denials.

Every test using `env` runs on in-memory SQLite and, when TEST_DATABASE_URL is set, on real PostgreSQL
(migrated schema incl. the append-only trigger). PostgreSQL-only tests skip on SQLite.
"""
import logging
from datetime import datetime

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import text
from sqlalchemy.orm import Session as SASession

import app.integrity_jobs as jobs
from app.audit_keys import build_keyring
from app.config import Settings, settings, validate_production_settings
from app.enterprise_core import (
    GENESIS_HASH, append_audit_event, compute_event_hash, compute_event_hash_keyed, verify_audit_chain,
)
from app.models import EnterpriseAuditEvent
from tests.test_config_security import production_settings
from tests.test_enterprise_core import env  # noqa: F401  (fixture)
from tests.test_kernel_integration import kenv, run  # noqa: F401  (fixture)
from tests.test_persistence_increment4 import role_env  # noqa: F401  (fixture, PostgreSQL only)

K1, K2 = "k" * 40, "m" * 40


def val(name, labels=None):
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


@pytest.fixture
def keys(monkeypatch):
    def set_keys(key="", key_id="k1", previous=""):
        monkeypatch.setattr(settings, "audit_hmac_key", key)
        monkeypatch.setattr(settings, "audit_hmac_key_id", key_id)
        monkeypatch.setattr(settings, "audit_hmac_previous_keys", previous)
    set_keys()
    return set_keys


def add_events(Session, org, n, actor=None):
    db = Session()
    from app.enterprise_core import set_rls_org
    set_rls_org(db, org)        # strict RLS (0041): a writer must be scoped to the organization it writes to
    for i in range(n):
        append_audit_event(db, org, actor, "test.event", "thing", i, {"i": i})
    db.commit()
    db.close()


def integ(caplog):
    return [r for r in caplog.records if r.name == "ai_business_os.integrity" and r.levelno >= logging.ERROR]


def verify(Session, org):
    db = Session()
    try:
        return verify_audit_chain(db, org)
    finally:
        db.close()


# ------------------------------------------------------------------------------------------------ keyed hash
def test_legacy_events_unchanged_without_key(env, keys):
    _, ids, _, Session = env
    add_events(Session, ids["a"], 2)
    db = Session()
    rows = db.query(EnterpriseAuditEvent).filter_by(organization_id=ids["a"]).order_by(EnterpriseAuditEvent.seq).all()
    assert [(r.hash_alg, r.hash_key_id) for r in rows] == [(None, None)] * 2
    assert all(r.event_hash == compute_event_hash(r) for r in rows)      # still the legacy unkeyed SHA-256
    db.close()
    res = verify(Session, ids["a"])
    assert res["valid"] and res["checked"] == 2
    assert res["segments"] == [{"alg": "sha256", "key_id": None, "from_seq": 1, "to_seq": 2, "count": 2}]


def test_mixed_legacy_then_keyed_chain_verifies_and_reports_segments(env, keys):
    _, ids, _, Session = env
    add_events(Session, ids["a"], 2)                      # legacy
    keys(K1, "k1")
    add_events(Session, ids["a"], 3)                      # keyed
    res = verify(Session, ids["a"])
    assert res["valid"] is True and res["checked"] == 5 and res["first_invalid_seq"] is None
    assert res["segments"] == [
        {"alg": "sha256", "key_id": None, "from_seq": 1, "to_seq": 2, "count": 2},
        {"alg": "hmac-sha256", "key_id": "k1", "from_seq": 3, "to_seq": 5, "count": 3}]
    db = Session()
    last = db.query(EnterpriseAuditEvent).filter_by(organization_id=ids["a"], seq=5).one()
    assert (last.hash_alg, last.hash_key_id) == ("hmac-sha256", "k1")
    assert last.event_hash != compute_event_hash(last)    # not the unkeyed hash
    db.close()


def test_key_rotation_current_plus_previous(env, keys):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 2)
    keys(K2, "k2", f"k1:{K1}")                            # rotate: k2 signs, k1 verifies
    add_events(Session, ids["a"], 2)
    res = verify(Session, ids["a"])
    assert res["valid"] is True
    assert [(s["key_id"], s["count"]) for s in res["segments"]] == [("k1", 2), ("k2", 2)]


def test_missing_key_for_recorded_key_id_fails_closed(env, keys):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 2)
    keys(K2, "k2")                                        # k1 retired WITHOUT keeping it as a previous key
    res = verify(Session, ids["a"])
    assert res["valid"] is False and res["reason"] == "key_unavailable" and res["key_id"] == "k1"
    assert res["first_invalid_seq"] == 1
    keys("", "k1")                                        # no key at all
    res = verify(Session, ids["a"])
    assert res["valid"] is False and res["reason"] == "key_unavailable"


def test_wrong_key_value_for_known_id_is_invalid(env, keys):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 2)
    keys(K2, "k1")                                        # same id, different secret
    assert verify(Session, ids["a"])["valid"] is False


def _rewrite_chain_with_unkeyed_hashes(conn, org, from_seq, new_details, keep_alg_columns=True):
    """What an attacker with DB write access (superuser, triggers bypassed) but WITHOUT the HMAC key can do: edit an
    event and recompute the whole chain with the public unkeyed algorithm, including the head."""
    rows = conn.execute(text(
        "SELECT id, organization_id, seq, actor_user_id, action, target_type, target_id, details, correlation_id, "
        "occurred_at, prev_hash FROM enterprise_audit_events WHERE organization_id = :o ORDER BY seq"), {"o": org}).all()
    prev = GENESIS_HASH
    for r in rows:
        e = EnterpriseAuditEvent(
            id=r.id, organization_id=r.organization_id, seq=r.seq, actor_user_id=r.actor_user_id, action=r.action,
            target_type=r.target_type, target_id=r.target_id, details=r.details, correlation_id=r.correlation_id,
            occurred_at=(datetime.fromisoformat(r.occurred_at) if isinstance(r.occurred_at, str) else r.occurred_at),
            prev_hash=prev)
        if r.seq == from_seq:
            e.details = new_details
        e.event_hash = compute_event_hash(e)             # the unkeyed-style recomputation
        conn.execute(text("UPDATE enterprise_audit_events SET details=:d, prev_hash=:p, event_hash=:h WHERE id=:i"),
                     {"d": e.details, "p": prev, "h": e.event_hash, "i": e.id})
        prev = e.event_hash
    conn.execute(text("UPDATE enterprise_audit_heads SET event_hash=:h WHERE organization_id=:o"),
                 {"h": prev, "o": org})


def _tamper_and_verify(Session, org, from_seq, mutate=None):
    """Tamper inside a transaction that is ALWAYS rolled back; verify through the same connection."""
    engine = Session.kw["bind"]
    with engine.connect() as conn:
        tx = conn.begin()
        try:
            if engine.dialect.name == "postgresql":     # superuser bypassing the append-only trigger
                conn.execute(text("SET LOCAL session_replication_role = replica"))
            _rewrite_chain_with_unkeyed_hashes(conn, org, from_seq, '{"forged":true}')
            if mutate:
                mutate(conn)
            with SASession(bind=conn) as s:
                return verify_audit_chain(s, org)
        finally:
            tx.rollback()


def test_tamper_with_unkeyed_recompute_is_undetectable_on_legacy_chain_but_caught_on_keyed(env, keys):
    _, ids, _, Session = env
    add_events(Session, ids["a"], 4)                      # legacy chain
    legacy = _tamper_and_verify(Session, ids["a"], 2)
    assert legacy["valid"] is True                        # the pre-increment-6 weakness, proven
    keys(K1, "k1")
    add_events(Session, ids["b"], 4)                      # keyed chain
    keyed = _tamper_and_verify(Session, ids["b"], 2)
    assert keyed["valid"] is False and keyed["first_invalid_seq"] == 1   # forged chain starts at seq 1: not HMAC
    assert verify(Session, ids["b"])["valid"] is True     # rollback restored the genuine chain


def test_downgrade_of_one_event_to_legacy_is_detected(env, keys):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 4)

    def flip_event_two_to_legacy(conn):
        conn.execute(text("UPDATE enterprise_audit_events SET hash_alg=NULL, hash_key_id=NULL "
                          "WHERE organization_id=:o AND seq=2"), {"o": ids["a"]})
    res = _tamper_and_verify(Session, ids["a"], 2, flip_event_two_to_legacy)
    assert res["valid"] is False


def test_tamper_event_details_of_keyed_event_detected_on_normal_path(env, keys):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 3)
    engine = Session.kw["bind"]
    with engine.connect() as conn:
        tx = conn.begin()
        try:
            if engine.dialect.name == "postgresql":
                conn.execute(text("SET LOCAL session_replication_role = replica"))
            conn.execute(text("UPDATE enterprise_audit_events SET details=:d WHERE organization_id=:o AND seq=2"),
                         {"o": ids["a"], "d": '{"x": 1}'})
            with SASession(bind=conn) as s:
                res = verify_audit_chain(s, ids["a"])
        finally:
            tx.rollback()
    assert res["valid"] is False and res["first_invalid_seq"] == 2 and res["checked"] == 1


def test_keyed_hash_binds_key_id():
    e = EnterpriseAuditEvent(id="i", organization_id=1, seq=1, actor_user_id=None, action="a", target_type="t",
                             target_id="1", details="{}", correlation_id="", occurred_at=datetime(2026, 1, 1),
                             prev_hash=GENESIS_HASH)
    assert compute_event_hash_keyed(e, "k1", b"s" * 32) != compute_event_hash_keyed(e, "k2", b"s" * 32)


# ------------------------------------------------------------------------------------- production validation
@pytest.mark.parametrize("overrides", [
    {"audit_hmac_key": ""},                                                # key missing
    {"audit_hmac_key": "short"},
    {"audit_hmac_key": "j" * 48},                                          # reuses jwt_secret
    {"audit_hmac_key": K1, "audit_hmac_key_id": "bad id!"},
    {"audit_hmac_key": K1, "audit_hmac_previous_keys": "nocolon"},
    {"audit_hmac_key": K1, "audit_hmac_previous_keys": "k1:" + K2},        # previous id == current id
    {"audit_hmac_key": K1, "audit_hmac_previous_keys": "old:tooshort"},
])
def test_production_requires_valid_audit_key(overrides):
    base = production_settings()
    cfg = Settings(**{**base.model_dump(), **overrides})
    with pytest.raises(RuntimeError) as exc:
        validate_production_settings(cfg)
    for secret in (K1, K2, overrides.get("audit_hmac_key", "")):
        assert not secret or secret not in str(exc.value)                  # key material is never in the message


def test_production_accepts_key_with_previous_and_dev_does_not_require_it():
    cfg = Settings(**{**production_settings().model_dump(), "audit_hmac_key": K1, "audit_hmac_key_id": "k2",
                      "audit_hmac_previous_keys": f"k1:{K2}"})
    validate_production_settings(cfg)
    validate_production_settings(Settings(environment="development"))
    assert "k" * 10 not in repr(build_keyring(K1, "k1", ""))              # repr hides key bytes


# -------------------------------------------------------------------------------------- scheduled verification
def test_sweep_counts_logs_and_gauges(env, keys, caplog):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 3)
    add_events(Session, ids["b"], 3)
    v0, i0, e0 = (val("aurora_audit_chain_verifications_total", {"result": r}) for r in ("valid", "invalid", "error"))
    with caplog.at_level(logging.ERROR, logger="ai_business_os.integrity"):
        out = jobs.verify_all_audit_chains(Session, now=lambda: 1234.0)
    assert {k: out[k] for k in ("valid", "invalid", "error", "organizations")} == {"valid": 2, "invalid": 0, "error": 0, "organizations": 2}
    assert val("aurora_audit_chain_last_verified_timestamp_seconds") == 1234.0
    assert val("aurora_audit_chain_invalid_orgs") == 0 and not integ(caplog)

    # break org B for real (superuser, trigger bypassed on PostgreSQL), committed, then restore afterwards
    engine = Session.kw["bind"]
    with engine.connect() as conn:
        tx = conn.begin()
        if engine.dialect.name == "postgresql":
            conn.execute(text("SET LOCAL session_replication_role = replica"))
        conn.execute(text("UPDATE enterprise_audit_events SET action='forged' WHERE organization_id=:o AND seq=2"),
                     {"o": ids["b"]})
        tx.commit()
    try:
        with caplog.at_level(logging.ERROR, logger="ai_business_os.integrity"):
            out = jobs.verify_all_audit_chains(Session, now=lambda: 2000.0)
    finally:
        with engine.connect() as conn:
            tx = conn.begin()
            if engine.dialect.name == "postgresql":
                conn.execute(text("SET LOCAL session_replication_role = replica"))
            conn.execute(text("UPDATE enterprise_audit_events SET action='test.event' WHERE organization_id=:o AND seq=2"),
                         {"o": ids["b"]})
            tx.commit()
    assert {k: out[k] for k in ("valid", "invalid", "error", "organizations")} == {"valid": 1, "invalid": 1, "error": 0, "organizations": 2}
    assert val("aurora_audit_chain_verifications_total", {"result": "invalid"}) == i0 + 1
    assert val("aurora_audit_chain_verifications_total", {"result": "valid"}) == v0 + 3
    assert val("aurora_audit_chain_invalid_orgs") == 1
    assert val("aurora_audit_chain_last_verified_timestamp_seconds") == 2000.0
    rec = integ(caplog)
    assert len(rec) == 1 and rec[0].event == "audit_chain_invalid"
    assert rec[0].organization_id == ids["b"] and rec[0].first_invalid_seq == 2
    assert K1 not in caplog.text
    assert jobs.verify_all_audit_chains(Session)["invalid"] == 0           # restored


def test_sweep_unverifiable_key_is_error_never_valid(env, keys, caplog):
    _, ids, _, Session = env
    keys(K1, "k1")
    add_events(Session, ids["a"], 2)
    keys(K2, "k2")
    e0 = val("aurora_audit_chain_verifications_total", {"result": "error"})
    before = val("aurora_audit_chain_last_verified_timestamp_seconds")
    with caplog.at_level(logging.ERROR, logger="ai_business_os.integrity"):
        out = jobs.verify_all_audit_chains(Session, now=lambda: 9e9)
    assert out["valid"] == 1 and out["error"] == 1 and out["invalid"] == 0     # org B has no events: valid
    assert val("aurora_audit_chain_verifications_total", {"result": "error"}) == e0 + 1
    assert val("aurora_audit_chain_unverifiable_orgs") == 1
    assert val("aurora_audit_chain_last_verified_timestamp_seconds") == before   # not advanced
    assert any(r.event == "audit_chain_unverifiable" and r.organization_id == ids["a"] for r in integ(caplog))


def test_sweep_db_error_per_org_is_counted_and_does_not_stop_others(env, keys, monkeypatch, caplog):
    _, ids, _, Session = env
    add_events(Session, ids["a"], 1)
    real = jobs.verify_audit_chain

    def boom(db, org):
        if org == ids["a"]:
            raise RuntimeError("db down")
        return real(db, org)
    monkeypatch.setattr(jobs, "verify_audit_chain", boom)
    out = jobs.verify_all_audit_chains(Session)
    assert out["error"] == 1 and out["valid"] == 1


def test_sweep_as_nosuperuser_nobypassrls_role_postgres(role_env, keys):
    client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role = role_env
    keys(K1, "k1")
    add_events(AppSession, ids["a"], 2)
    add_events(AppSession, ids["b"], 2)
    out = jobs.verify_all_audit_chains(AppSession)
    assert out["valid"] == 2 and out["invalid"] == 0 and out["error"] == 0
    with app_engine.connect() as c:                       # proof: the role really is subject to RLS
        assert c.execute(text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user")).scalar() is False


# ------------------------------------------------------------------------------------------ RLS re-check
def test_rls_recheck_updates_gauges_and_logs_regression(env, monkeypatch, caplog):
    _, ids, _, Session = env
    engine = Session.kw["bind"]
    jobs._last_rls_ok = None
    with caplog.at_level(logging.ERROR, logger="ai_business_os.integrity"):
        assert jobs.recheck_rls(engine) == [] or engine.dialect.name == "postgresql"
    if engine.dialect.name != "postgresql":
        assert val("aurora_rls_check_ok") == 1 and not integ(caplog)
    monkeypatch.setattr(jobs, "rls_policy_problems", lambda conn: ["rls_not_forced:outbox_events"])
    monkeypatch.setattr(jobs, "rls_role_problems", lambda conn: [])
    jobs._last_rls_ok = True
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="ai_business_os.integrity"):
        assert jobs.recheck_rls(engine) == ["rls_not_forced:outbox_events"]
    assert val("aurora_rls_check_ok") == 0 and val("aurora_rls_check_problems", {"problem": "rls_not_forced"}) == 1
    rec = integ(caplog)
    assert len(rec) == 1 and rec[0].event == "rls_recheck_problems" and rec[0].regression is True
    monkeypatch.setattr(jobs, "rls_policy_problems", lambda conn: [])
    assert jobs.recheck_rls(engine) == [] and val("aurora_rls_check_ok") == 1
    assert val("aurora_rls_check_problems", {"problem": "rls_not_forced"}) == 0


def test_rls_recheck_check_failure_is_error_and_never_raises(monkeypatch, caplog):
    class Bad:
        def connect(self):
            raise RuntimeError("db down")
    jobs._last_rls_ok = True
    with caplog.at_level(logging.ERROR, logger="ai_business_os.integrity"):
        assert jobs.recheck_rls(Bad()) == ["check_failed"]
    assert val("aurora_rls_check_ok") == 0 and val("aurora_rls_check_problems", {"problem": "check_failed"}) == 1
    assert any(r.event == "rls_recheck_failed" and r.regression is True for r in integ(caplog))


def test_rls_recheck_detects_real_regression_on_postgres(role_env, caplog):
    client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role = role_env
    jobs._last_rls_ok = None
    assert jobs.recheck_rls(app_engine) == []
    assert val("aurora_rls_check_ok") == 1
    with owner_engine.begin() as c:
        c.execute(text("ALTER TABLE outbox_events NO FORCE ROW LEVEL SECURITY"))
    try:
        with caplog.at_level(logging.ERROR, logger="ai_business_os.integrity"):
            problems = jobs.recheck_rls(app_engine)
        assert problems == ["rls_not_forced:outbox_events"]
        assert val("aurora_rls_check_ok") == 0
        assert any(r.event == "rls_recheck_problems" and r.regression is True for r in integ(caplog))
    finally:
        with owner_engine.begin() as c:
            c.execute(text("ALTER TABLE outbox_events FORCE ROW LEVEL SECURITY"))
    assert jobs.recheck_rls(app_engine) == [] and val("aurora_rls_check_ok") == 1


# ----------------------------------------------------------------------------------------------- scheduling
def test_scheduler_off_by_default_and_runs_enabled_jobs_on_interval(monkeypatch):
    calls = []
    monkeypatch.setattr(jobs, "verify_all_audit_chains", lambda f: calls.append("audit") or {})
    monkeypatch.setattr(jobs, "recheck_rls", lambda e: calls.append("rls") or [])
    jobs.run_integrity_jobs(None, None, lambda: False, audit_interval=0, rls_interval=0)   # returns at once
    assert calls == []
    now = {"t": 0.0}
    stop = {"n": 0}

    def should_stop():
        stop["n"] += 1
        return stop["n"] > 13

    def sleep(s):
        now["t"] += 1.0
    jobs.run_integrity_jobs(None, None, should_stop, audit_interval=5, rls_interval=0,
                            sleep=sleep, clock=lambda: now["t"])
    assert calls == ["audit", "audit", "audit"] and "rls" not in calls     # t=0, 5, 10


def test_scheduler_survives_a_crashing_job(monkeypatch):
    calls = []

    def bad(f):
        calls.append(1)
        raise RuntimeError("x")
    monkeypatch.setattr(jobs, "verify_all_audit_chains", bad)
    n = {"i": 0}

    def should_stop():
        n["i"] += 1
        return n["i"] > 3
    jobs.run_integrity_jobs(None, None, should_stop, audit_interval=1, rls_interval=0,
                            sleep=lambda s: None, clock=lambda c=iter(range(100)): next(c))
    assert len(calls) >= 2


def test_worker_start_is_off_unless_interval_set(monkeypatch):
    import distributed_worker as w
    monkeypatch.setattr(settings, "audit_verify_interval_seconds", 0)
    monkeypatch.setattr(settings, "rls_recheck_interval_seconds", 0)
    assert w.start_integrity_jobs() is None


# ------------------------------------------------------------------------------------------ tool denials
def test_tool_denial_counter_is_bounded():
    from app.metrics import record_tool_denial
    b = val("aurora_tool_denials_total", {"code": "other"})
    record_tool_denial("whatever-user-controlled-123")
    record_tool_denial(None)
    assert val("aurora_tool_denials_total", {"code": "other"}) == b + 2
    k = val("aurora_tool_denials_total", {"code": "kill_switch"})
    record_tool_denial("kill_switch")
    assert val("aurora_tool_denials_total", {"code": "kill_switch"}) == k + 1


def test_tool_denials_counted_end_to_end_through_the_kernel(kenv):
    client, ids, h, Session, kernel, tasks = kenv
    na = val("aurora_tool_denials_total", {"code": "tool_not_allowed"})
    tb = val("aurora_tool_denials_total", {"code": "tool_blocked"})
    r = run(client, ids["a"], h["admin_a"], tasks["a"], agent="tool_agent", key="key-deny-0001",
            payload={"tool": "shell.exec"})                                            # guard: not in context allow-list
    assert r.json()["status"] == "failed"
    r2 = run(client, ids["a"], h["admin_a"], tasks["a"], agent="tool_agent", key="key-deny-0002",
             permissions=["notes.read"], payload={"tool": "notes.read", "via": "gateway"})   # gateway: tenant allow-list
    assert r2.json()["status"] == "failed"
    assert val("aurora_tool_denials_total", {"code": "tool_not_allowed"}) == na + 1
    assert val("aurora_tool_denials_total", {"code": "tool_blocked"}) == tb + 1
