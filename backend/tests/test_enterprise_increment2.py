"""Enterprise core increment 2: authz audit, tasks API, hardening fixes (B1-B9), outbox relay, RLS.

`env`-based tests run on SQLite and (with TEST_DATABASE_URL) real PostgreSQL; tests taking `pg_engine` are
PostgreSQL-only because they exercise locks, triggers, TRUNCATE guards and Row-Level Security.
"""
import secrets
import threading

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import app
from app.db import Base
from app.enterprise_core import (
    GENESIS_HASH, append_audit_event, consume_approval, decode_cursor, encode_cursor, purge_expired_idempotency,
    relay_outbox_events_once, set_rls_org, verify_audit_chain,
)
from app.models import (
    Company, EnterpriseApproval, EnterpriseAuditEvent, IdempotencyRecord, Membership, OutboxEvent, Task, User, now_utc,
)
from app.problem import ProblemError
from tests.test_enterprise_core import BIND, domain, env, post_approval  # noqa: F401  (env is a fixture)

from datetime import timedelta

ORG = "/api/v1/organizations/{}"


# ----------------------------------------------------------------------------- authorization audit
def test_every_decision_is_audited_allow_and_deny(env):
    client, ids, h, Session = env
    base = ORG.format(ids["a"])
    assert client.get(base + "/approvals", headers=h["viewer_a"]).status_code == 200      # allow
    assert client.get(base + "/audit-events", headers=h["viewer_a"]).status_code == 403   # deny
    assert client.get(base + "/audit-events", headers=h["owner_a"]).status_code == 200
    db = Session()
    rows = db.query(EnterpriseAuditEvent).filter_by(organization_id=ids["a"]).order_by(EnterpriseAuditEvent.seq).all()
    assert [(r.action, r.target_id) for r in rows] == [
        ("authz.deny", "audit.read")]  # allowed READS are no longer chained (I2B-4); denials and writes are
    assert '"reason": "permission_denied"' in rows[0].details and '"role": "viewer"' in rows[0].details
    assert verify_audit_chain(db, ids["a"])["valid"]
    # outsiders (404) cannot write into another organization's chain
    client.get(base + "/approvals", headers=h["owner_b"])
    assert db.query(EnterpriseAuditEvent).filter_by(organization_id=ids["a"]).count() == 1
    db.close()


# ----------------------------------------------------------------------------- tasks API
def create_task(client, org, hdrs, key="task-key-0001", **body):
    return client.post(ORG.format(org) + "/tasks", json={"title": "Ship it", **body},
                       headers={**hdrs, "Idempotency-Key": key})


def test_tasks_create_emits_event_audit_and_is_idempotent(env):
    client, ids, h, Session = env
    r = create_task(client, ids["a"], h["admin_a"], priority="high")
    assert r.status_code == 201 and r.json()["organization_id"] == ids["a"] and r.json()["status"] == "pending"
    replay = create_task(client, ids["a"], h["admin_a"], priority="high")
    assert replay.status_code == 201 and replay.json() == r.json() and replay.headers["idempotent-replay"] == "true"
    clash = create_task(client, ids["a"], h["admin_a"], priority="low")
    assert clash.status_code == 422 and clash.json()["code"] == "idempotency_key_reuse"
    missing = client.post(ORG.format(ids["a"]) + "/tasks", json={"title": "x y"}, headers=h["admin_a"])
    assert missing.status_code == 428
    db = Session()
    events = db.query(OutboxEvent).filter_by(organization_id=ids["a"]).all()
    assert [e.event_type for e in events] == ["aurora.task.created.v1"] and events[0].aggregate_id == str(r.json()["id"])
    assert db.query(Task).count() == 1
    assert db.query(EnterpriseAuditEvent).filter_by(action="task.created").count() == 1
    db.close()


def test_tasks_rbac_and_tenant_isolation(env):
    client, ids, h, _ = env
    assert create_task(client, ids["a"], h["viewer_a"]).status_code == 403
    tid = create_task(client, ids["a"], h["admin_a"]).json()["id"]
    assert client.get(ORG.format(ids["a"]) + f"/tasks/{tid}", headers=h["viewer_a"]).status_code == 200
    for path in ("/tasks", f"/tasks/{tid}"):
        assert client.get(ORG.format(ids["a"]) + path, headers=h["owner_b"]).status_code == 404
    other = client.get(ORG.format(ids["b"]) + f"/tasks/{tid}", headers=h["owner_b"])
    assert other.status_code == 404 and other.json()["code"] == "task_not_found"
    assert client.get(ORG.format(ids["b"]) + "/tasks", headers=h["owner_b"]).json()["items"] == []
    bad = create_task(client, ids["a"], h["admin_a"], key="task-key-0002", assigned_to=999999)
    assert bad.status_code == 422 and bad.json()["code"] == "assignee_not_member"


def test_tasks_cursor_pagination_and_filter(env):
    client, ids, h, _ = env
    for i in range(5):
        assert create_task(client, ids["a"], h["admin_a"], key=f"task-key-000{i}").status_code == 201
    url = ORG.format(ids["a"]) + "/tasks"
    p1 = client.get(url + "?limit=2", headers=h["viewer_a"]).json()
    p2 = client.get(url + f"?limit=2&cursor={p1['next_cursor']}", headers=h["viewer_a"]).json()
    p3 = client.get(url + f"?limit=2&cursor={p2['next_cursor']}", headers=h["viewer_a"]).json()
    got = [t["id"] for p in (p1, p2, p3) for t in p["items"]]
    assert got == sorted(set(got), reverse=True) and len(got) == 5 and p3["next_cursor"] is None
    assert client.get(url + "?status=completed", headers=h["viewer_a"]).json()["items"] == []
    assert client.get(url + "?status=bogus", headers=h["viewer_a"]).status_code == 422
    assert client.get(url + "?cursor=!!!", headers=h["viewer_a"]).json()["code"] == "invalid_cursor"


def test_task_lifecycle_events(env):
    client, ids, h, Session = env
    tid = create_task(client, ids["a"], h["admin_a"]).json()["id"]
    base = ORG.format(ids["a"]) + f"/tasks/{tid}"
    r = client.post(base + "/start", headers=h["admin_a"])  # still pending
    assert r.status_code == 409 and r.json()["code"] == "invalid_task_transition"
    from tests.task_state_helpers import force_task_state
    db = Session(); force_task_state(db, tid, "approved"); db.commit(); db.close()
    assert client.post(base + "/start", headers=h["viewer_a"]).status_code == 403
    assert client.post(base + "/start", headers=h["admin_a"]).json()["status"] == "in_progress"
    assert client.post(base + "/start", headers=h["admin_a"]).status_code == 409
    assert client.post(base + "/complete", headers=h["admin_a"]).json()["status"] == "completed"
    db = Session()
    types = [o.event_type for o in db.query(OutboxEvent).order_by(OutboxEvent.created_at)]
    assert sorted(types) == ["aurora.task.completed.v1", "aurora.task.created.v1", "aurora.task.started.v1"]
    assert verify_audit_chain(db, ids["a"])["valid"]
    db.close()


# ----------------------------------------------------------------------------- B4 approvals: expiry, single use
def grant(client, org, hdrs_req, hdrs_dec, key="appr-key-0001", **body):
    aid = post_approval(client, org, hdrs_req, key=key, body={**BIND, **body}).json()["id"]
    r = client.post(ORG.format(org) + f"/approvals/{aid}/grant", json=BIND, headers=hdrs_dec)
    assert r.status_code == 200, r.text
    return aid


def consume(client, org, aid, hdrs, body=None):
    return client.post(ORG.format(org) + f"/approvals/{aid}/consume", json=body or BIND, headers=hdrs)


def test_approval_single_use_and_binding_checked_at_use_time(env):
    client, ids, h, Session = env
    aid = grant(client, ids["a"], h["admin_a"], h["owner_a"])
    assert client.get(ORG.format(ids["a"]) + f"/approvals/{aid}", headers=h["owner_a"]).json()["expires_at"]
    assert consume(client, ids["a"], aid, h["viewer_a"]).status_code == 403
    mismatch = consume(client, ids["a"], aid, h["admin_a"], {**BIND, "target_id": "rel-2"})
    assert mismatch.status_code == 409 and mismatch.json()["code"] == "approval_binding_mismatch"
    ok = consume(client, ids["a"], aid, h["admin_a"])
    assert ok.status_code == 200 and ok.json()["consumed_at"] and ok.json()["consumed_by"]
    again = consume(client, ids["a"], aid, h["admin_a"])
    assert again.status_code == 409 and again.json()["code"] == "approval_already_consumed"
    db = Session()
    actions = [e.action for e in db.query(EnterpriseAuditEvent).order_by(EnterpriseAuditEvent.seq)]
    assert actions.count("approval.consumed") == 1 and actions.count("approval.consume_denied") == 2
    assert "aurora.approval.consumed.v1" in [o.event_type for o in db.query(OutboxEvent)]
    db.close()


def test_approval_not_granted_and_expired(env):
    client, ids, h, Session = env
    pending = post_approval(client, ids["a"], h["admin_a"], key="appr-key-0002").json()["id"]
    r = consume(client, ids["a"], pending, h["admin_a"])
    assert r.status_code == 409 and r.json()["code"] == "approval_not_granted"
    aid = grant(client, ids["a"], h["admin_a"], h["owner_a"], key="appr-key-0003")
    db = Session()
    db.get(EnterpriseApproval, aid).expires_at = now_utc() - timedelta(seconds=1); db.commit()
    r = consume(client, ids["a"], aid, h["admin_a"])
    assert r.status_code == 409 and r.json()["code"] == "approval_expired"
    # an expired PENDING request cannot be granted either
    p2 = post_approval(client, ids["a"], h["admin_a"], key="appr-key-0004").json()["id"]
    db.get(EnterpriseApproval, p2).expires_at = now_utc() - timedelta(seconds=1); db.commit(); db.close()
    g = client.post(ORG.format(ids["a"]) + f"/approvals/{p2}/grant", json=BIND, headers=h["owner_a"])
    assert g.status_code == 409 and g.json()["code"] == "approval_expired"
    short = post_approval(client, ids["a"], h["admin_a"], key="appr-key-0005", body={**BIND, "ttl_seconds": 5})
    assert short.status_code == 422  # ttl below the 60s floor


# ----------------------------------------------------------------------------- B3 ORM bulk guard / B6 / B7 / B9
def test_orm_bulk_update_delete_of_audit_events_blocked(env):
    client, ids, h, Session = env
    post_approval(client, ids["a"], h["admin_a"])
    db = Session()
    with pytest.raises(ProblemError):
        db.query(EnterpriseAuditEvent).delete()
    with pytest.raises(ProblemError):
        db.query(EnterpriseAuditEvent).update({"action": "x"})
    db.rollback()
    assert db.query(EnterpriseAuditEvent).count() >= 2
    db.close()


def test_cursor_bounds():
    for bad in (-1, 2**31, 2**63):
        with pytest.raises(ProblemError) as e:
            decode_cursor(encode_cursor(bad))
        assert e.value.status_code == 400
    assert decode_cursor(encode_cursor(0)) == 0 and decode_cursor(None) is None


def test_unhandled_error_is_problem_json_with_correlation_id(env, monkeypatch):
    client, ids, h, _ = env
    import app.enterprise_api as api_mod
    monkeypatch.setattr(api_mod, "verify_audit_chain", lambda *a, **k: 1 / 0)
    client._transport.raise_server_exceptions = False  # respond like production instead of re-raising
    r = client.get(ORG.format(ids["a"]) + "/audit-events/verify",
                   headers={**h["owner_a"], "X-Correlation-ID": "corr-99999999"})
    assert r.status_code == 500 and r.headers["content-type"].startswith("application/problem+json")
    assert r.json()["correlation_id"] == "corr-99999999" and r.headers["x-correlation-id"] == "corr-99999999"
    assert "division" not in r.text


def test_idempotency_ttl_purge(env):
    client, ids, h, Session = env
    post_approval(client, ids["a"], h["admin_a"])
    db = Session()
    rec = db.query(IdempotencyRecord).one()
    rec.created_at = now_utc() - timedelta(days=30); db.commit()
    assert purge_expired_idempotency(db, 7) == 1 and db.query(IdempotencyRecord).count() == 0
    db.close()


# ----------------------------------------------------------------------------- outbox relay (B5)
class FakeRedis:
    def __init__(self):
        self.sent = []

    def xadd(self, stream, fields, **kw):
        self.sent.append((stream, fields))


def test_outbox_relay_publishes_once_to_events_stream(env):
    client, ids, h, Session = env
    create_task(client, ids["a"], h["admin_a"])
    post_approval(client, ids["a"], h["admin_a"])
    db, fake = Session(), FakeRedis()
    assert relay_outbox_events_once(db, fake) == 2
    assert {f["event_type"] for _, f in fake.sent} == {"aurora.task.created.v1", "aurora.approval.requested.v1"}
    assert all(s == "aurora:events" and f["event_id"] and f["organization_id"] == str(ids["a"]) for s, f in fake.sent)
    assert all(o.published_at is not None for o in db.query(OutboxEvent))
    assert relay_outbox_events_once(db, fake) == 0 and len(fake.sent) == 2
    db.close()


# ----------------------------------------------------------------------------- B2 on SQLite and PostgreSQL
def test_tail_truncation_detected_via_head(env):
    client, ids, h, Session = env
    post_approval(client, ids["a"], h["admin_a"])
    db = Session()
    assert verify_audit_chain(db, ids["a"])["valid"]
    last = db.query(EnterpriseAuditEvent).filter_by(organization_id=ids["a"]).order_by(EnterpriseAuditEvent.seq.desc()).first()
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("ALTER TABLE enterprise_audit_events DISABLE TRIGGER USER"))
    db.execute(text("DELETE FROM enterprise_audit_events WHERE id = :i"), {"i": last.id})
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("ALTER TABLE enterprise_audit_events ENABLE TRIGGER USER"))
    db.commit(); db.expire_all()
    res = verify_audit_chain(db, ids["a"])
    assert res["valid"] is False and res["reason"] == "head_mismatch"
    db.close()


# ----------------------------------------------------------------------------- PostgreSQL-only
def _org_user(db, name):
    org = Company(name=name)
    user = User(email=f"{name}-{secrets.token_hex(3)}@t.local", full_name=name, password_hash="x")
    db.add_all([org, user]); db.flush()
    return org, user


def test_pg_b1_concurrent_approval_requests_do_not_deadlock(pg_engine):
    """Approval row insert (KEY SHARE on company) then audit append; two txns in one org must not deadlock."""
    Session = sessionmaker(bind=pg_engine, autoflush=False, expire_on_commit=False)
    s = Session(); org, user = _org_user(s, "org"); s.commit(); org_id, user_id = org.id, user.id; s.close()
    barrier, errors = threading.Barrier(2, timeout=20), []

    def worker(n):
        db = Session()
        try:
            db.execute(text("SET LOCAL lock_timeout = '15s'"))
            db.add(EnterpriseApproval(id=f"00000000-0000-0000-0000-00000000000{n}", organization_id=org_id,
                                      operation="deploy.release", target_type="release", target_id=str(n),
                                      artifact_digest="sha256:" + "a" * 64, policy_version="iam.v1",
                                      requested_by=user_id))
            db.flush()
            barrier.wait()  # both now hold KEY SHARE on the company row
            append_audit_event(db, org_id, user_id, "approval.requested", "approval", n)
            db.commit()
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc)); db.rollback()
        finally:
            db.close()

    threads = [threading.Thread(target=worker, args=(n,)) for n in (1, 2)]
    [t.start() for t in threads]; [t.join(60) for t in threads]
    assert not errors, errors
    s = Session()
    res = verify_audit_chain(s, org_id)
    assert (res["valid"], res["checked"], res["first_invalid_seq"]) == (True, 2, None)
    s.close()


def test_pg_b4_concurrent_consume_succeeds_exactly_once(pg_engine):
    Session = sessionmaker(bind=pg_engine, autoflush=False, expire_on_commit=False)
    s = Session(); org, user = _org_user(s, "org2")
    appr = EnterpriseApproval(id="11111111-1111-1111-1111-111111111111", organization_id=org.id, status="granted",
                              requested_by=user.id, expires_at=now_utc() + timedelta(hours=1), **BIND)
    s.add(appr); s.commit(); org_id, user_id = org.id, user.id; s.close()
    barrier, results = threading.Barrier(2, timeout=20), []

    def worker():
        db = Session()
        try:
            barrier.wait()
            consume_approval(db, org_id, user_id, "11111111-1111-1111-1111-111111111111", BIND)
            db.commit(); results.append("ok")
        except ProblemError as exc:
            results.append(exc.code)
        finally:
            db.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    [t.start() for t in threads]; [t.join(60) for t in threads]
    assert sorted(results) == ["approval_already_consumed", "ok"], results


def test_pg_b3_trigger_blocks_update_delete_truncate(pg_engine):
    Session = sessionmaker(bind=pg_engine, autoflush=False, expire_on_commit=False)
    s = Session(); org, user = _org_user(s, "org3"); append_audit_event(s, org.id, user.id, "x.y", "t", 1); s.commit()
    for stmt in ("UPDATE enterprise_audit_events SET action='tampered'", "DELETE FROM enterprise_audit_events",
                 "TRUNCATE enterprise_audit_events CASCADE"):
        with pytest.raises(Exception, match="append-only"):
            s.execute(text(stmt))
        s.rollback()
    assert s.execute(text("SELECT count(*) FROM enterprise_audit_events")).scalar() == 1
    s.close()


@pytest.fixture
def rls_world(pg_engine):
    """Two orgs with tasks, plus a NON-superuser, NOBYPASSRLS application role connected via its own engine."""
    Session = sessionmaker(bind=pg_engine, autoflush=False, expire_on_commit=False)
    s = Session()
    a, ua = _org_user(s, "rls-a"); b, ub = _org_user(s, "rls-b")
    s.add_all([Task(company_id=a.id, title="task A", created_by=ua.id), Task(company_id=b.id, title="task B", created_by=ub.id)])
    role, pw = "aurora_rls_app_" + secrets.token_hex(3), secrets.token_hex(12)
    s.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD '{pw}' NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE"))
    s.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}"))
    s.execute(text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}"))
    s.commit()
    url = pg_engine.url.set(username=role, password=pw)
    app_engine = create_engine(url)
    yield app_engine, a.id, b.id, role, pg_engine
    app_engine.dispose()
    with pg_engine.begin() as conn:
        owner = conn.execute(text("SELECT current_user")).scalar()
        for table in ("tasks", "enterprise_approvals"):  # DROP OWNED would otherwise drop role-owned tables
            conn.execute(text(f"ALTER TABLE {table} OWNER TO {owner}"))
        conn.execute(text(f"DROP OWNED BY {role}"))
        conn.execute(text(f"DROP ROLE {role}"))
    s.close()


def test_pg_rls_blocks_cross_tenant_rows_for_non_owner_role(rls_world):
    app_engine, a, b, role, _ = rls_world
    S = sessionmaker(bind=app_engine, autoflush=False, expire_on_commit=False)
    db = S()
    assert db.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one() == (False, False)
    # unscoped session: STRICT since 0041 (fail closed), no rows; only the explicit system scope sees both
    from app.rls_system import system_scope
    assert db.execute(text("SELECT count(*) FROM tasks")).scalar() == 0
    db.rollback()
    with system_scope(db, "system_test"):
        assert db.execute(text("SELECT count(*) FROM tasks")).scalar() == 2
    db.rollback()
    set_rls_org(db, a)
    assert [r[0] for r in db.execute(text("SELECT title FROM tasks"))] == ["task A"]
    assert db.execute(text("SELECT count(*) FROM tasks WHERE company_id = :b"), {"b": b}).scalar() == 0
    assert db.execute(text("UPDATE tasks SET title='hijack' WHERE company_id = :b"), {"b": b}).rowcount == 0
    db.commit()  # new transaction: after_begin re-applies the org context (no silent unscoping)
    assert [r[0] for r in db.execute(text("SELECT title FROM tasks"))] == ["task A"]
    with pytest.raises(Exception, match="row-level security"):
        db.execute(text("INSERT INTO tasks (company_id, title, created_by, status, priority, description) "
                        "SELECT :b, 'planted', id, 'pending', 'low', '' FROM users LIMIT 1"), {"b": b})
    db.rollback()
    set_rls_org(db, b)
    assert [r[0] for r in db.execute(text("SELECT title FROM tasks"))] == ["task B"]
    db.close()
    # a fresh session on the same pooled connection starts unscoped again (and strict): nothing leaked
    db2 = S()
    assert db2.execute(text("SELECT count(*) FROM tasks")).scalar() == 0
    db2.close()


def test_pg_rls_covers_enterprise_tables_and_force_applies_to_owner(rls_world):
    app_engine, a, b, role, admin_engine = rls_world
    with admin_engine.begin() as conn:  # make the app role the OWNER: FORCE must still restrict it
        conn.execute(text(f"ALTER TABLE enterprise_approvals OWNER TO {role}"))
        conn.execute(text(f"ALTER TABLE tasks OWNER TO {role}"))
        conn.execute(text("INSERT INTO enterprise_approvals (id, organization_id, operation, target_type, target_id, "
                          "artifact_digest, policy_version, status, requested_by, decision_reason, created_at) "
                          "SELECT 'ap-' || c.id, c.id, 'o.p', 't', '1', 'sha256:x', 'iam.v1', 'pending', "
                          "(SELECT min(id) FROM users), '', now() FROM companies c"))
    S = sessionmaker(bind=app_engine, autoflush=False, expire_on_commit=False)
    from app.rls_system import system_scope
    db = S()
    assert db.execute(text("SELECT count(*) FROM enterprise_approvals")).scalar() == 0     # strict (0041): unscoped = nothing
    db.rollback()
    with system_scope(db, "system_test"):
        assert db.execute(text("SELECT count(*) FROM enterprise_approvals")).scalar() == 2
    db.rollback()
    set_rls_org(db, a)
    assert db.execute(text("SELECT count(*) FROM enterprise_approvals")).scalar() == 1
    assert db.execute(text("SELECT count(*) FROM tasks")).scalar() == 1
    db.close()
    with admin_engine.connect() as conn:  # every protected table has RLS enabled + forced
        flags = dict(conn.execute(text("SELECT relname, relrowsecurity AND relforcerowsecurity FROM pg_class "
                                       "WHERE relname = ANY(:t)"), {"t": [
            "tasks", "enterprise_audit_events", "enterprise_audit_heads", "enterprise_approvals",
            "outbox_events", "idempotency_records"]}).all())
    assert len(flags) == 6 and all(flags.values()), flags
