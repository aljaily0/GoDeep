"""Enterprise core (Phase 1 inc. 1): tenancy, audit chain, approvals, problem+json, pagination, idempotency.

Runs on in-memory SQLite (no PostgreSQL needed); PG-only features (row locks, audit triggers) are not exercised.
"""
import json
from datetime import timedelta

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

try:
    import psycopg  # noqa: F401
except ImportError:  # env without the PostgreSQL driver: app.db only needs an engine object at import time
    import sqlalchemy as _sa
    _real_create_engine = _sa.create_engine
    _sa.create_engine = lambda *a, **k: _real_create_engine("sqlite://")
    try:
        import app.db  # noqa: F401
    finally:
        _sa.create_engine = _real_create_engine

from app.api import app
from app.config import settings
from app.db import Base, get_db
from app.kernel_stores import metadata as kernel_metadata
from app.enterprise_core import append_audit_event, verify_audit_chain
from app.models import AuthSession, Company, EnterpriseAuditEvent, Membership, OutboxEvent, User, now_utc
from app.security import hash_password, make_token

DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64
BIND = {"operation": "deploy.release", "target_type": "release", "target_id": "rel-1",
        "artifact_digest": DIGEST, "policy_version": "iam.v1"}


@pytest.fixture(params=["sqlite", "postgres"])
def env(request):
    """Every test runs on in-memory SQLite and, when TEST_DATABASE_URL is set, on real PostgreSQL."""
    if request.param == "postgres":
        engine = request.getfixturevalue("pg_engine")  # migrated schema (incl. audit trigger), truncated
    else:
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        kernel_metadata.create_all(engine)   # kernel tables (on PostgreSQL: migration 0027), e.g. kill switches
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = Session()
    org_a, org_b = Company(name="A"), Company(name="B")
    users = {n: User(email=f"{n}@t.local", full_name=n, password_hash=hash_password("x" * 14))
             for n in ("owner_a", "admin_a", "viewer_a", "owner_b", "manager_a")}
    db.add_all([org_a, org_b, *users.values()]); db.flush()
    db.add_all([Membership(user_id=users["owner_a"].id, company_id=org_a.id, role="owner"),
                Membership(user_id=users["admin_a"].id, company_id=org_a.id, role="admin"),
                Membership(user_id=users["viewer_a"].id, company_id=org_a.id, role="viewer"),
                Membership(user_id=users["owner_b"].id, company_id=org_b.id, role="owner"),
                Membership(user_id=users["manager_a"].id, company_id=org_a.id, role="manager")])
    headers = {}
    for name, u in users.items():
        tok = make_token(u.id, u.token_version)
        sid = jwt.decode(tok, settings.jwt_secret, algorithms=[settings.jwt_algorithm])["sid"]
        db.add(AuthSession(session_id=sid, user_id=u.id, expires_at=now_utc() + timedelta(hours=1)))
        headers[name] = {"Authorization": f"Bearer {tok}"}
    db.commit()
    ids = {"a": org_a.id, "b": org_b.id}

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override
    with TestClient(app) as client:
        yield client, ids, headers, Session
    app.dependency_overrides.clear()
    if request.param == "sqlite":
        engine.dispose()


def domain(items):
    """Drop authz.allow/deny decision events (every /api/v1 request audits its own authorization)."""
    return [e for e in items if not e["action"].startswith("authz.")]


def post_approval(client, org, hdrs, key="key-00000001", body=None):
    return client.post(f"/api/v1/organizations/{org}/approvals", json=body or BIND,
                       headers={**hdrs, "Idempotency-Key": key})


def test_cross_tenant_read_denied(env):
    client, ids, h, _ = env
    r = post_approval(client, ids["a"], h["admin_a"])
    assert r.status_code == 201
    aid = r.json()["id"]
    for path in ("audit-events", "audit-events/verify", "approvals", f"approvals/{aid}"):
        resp = client.get(f"/api/v1/organizations/{ids['a']}/{path}", headers=h["owner_b"])
        assert resp.status_code == 404, path
    # even via the other tenant's own URL, org A's approval id is not visible
    assert client.get(f"/api/v1/organizations/{ids['b']}/approvals/{aid}", headers=h["owner_b"]).status_code == 404
    assert client.get(f"/api/v1/organizations/{ids['b']}/approvals", headers=h["owner_b"]).json()["items"] == []
    assert domain(client.get(f"/api/v1/organizations/{ids['b']}/audit-events", headers=h["owner_b"]).json()["items"]) == []


def test_rbac_denies_viewer_audit_read_and_decide(env):
    client, ids, h, _ = env
    assert client.get(f"/api/v1/organizations/{ids['a']}/audit-events", headers=h["viewer_a"]).status_code == 403
    aid = post_approval(client, ids["a"], h["admin_a"]).json()["id"]
    r = client.post(f"/api/v1/organizations/{ids['a']}/approvals/{aid}/grant", json=BIND, headers=h["viewer_a"])
    assert r.status_code == 403 and r.json()["code"] == "permission_denied"


def test_unauthenticated_is_problem_json(env):
    client, ids, _, _ = env
    r = client.get(f"/api/v1/organizations/{ids['a']}/audit-events")
    assert r.status_code == 401
    assert r.headers["content-type"].startswith("application/problem+json")


def test_audit_chain_integrity_and_tamper_detection(env):
    client, ids, h, Session = env
    aid = post_approval(client, ids["a"], h["admin_a"]).json()["id"]
    r = client.post(f"/api/v1/organizations/{ids['a']}/approvals/{aid}/grant", json=BIND, headers=h["owner_a"])
    assert r.status_code == 200
    events = client.get(f"/api/v1/organizations/{ids['a']}/audit-events", headers=h["owner_a"]).json()["items"]
    assert [e["action"] for e in domain(events)] == ["approval.granted", "approval.requested"]  # newest first
    assert events[-1]["prev_hash"] == "0" * 64
    assert all(events[i]["prev_hash"] == events[i + 1]["event_hash"] for i in range(len(events) - 1))
    assert client.get(f"/api/v1/organizations/{ids['a']}/audit-events/verify", headers=h["owner_a"]).json()["valid"] is True
    db = Session()
    assert verify_audit_chain(db, ids["a"])["valid"]
    # tamper directly at SQL level (bypassing ORM append-only guard)
    pg = db.get_bind().dialect.name == "postgresql"
    if pg:  # the DB trigger correctly blocks this; an owner/DBA can still disable it, which is what we simulate
        db.execute(text("ALTER TABLE enterprise_audit_events DISABLE TRIGGER USER"))
    db.execute(text("UPDATE enterprise_audit_events SET details=:d WHERE seq=1"), {"d": '{"x": 1}'})
    if pg:
        db.execute(text("ALTER TABLE enterprise_audit_events ENABLE TRIGGER USER"))
    db.commit()
    res = client.get(f"/api/v1/organizations/{ids['a']}/audit-events/verify", headers=h["owner_a"]).json()
    assert {k: res[k] for k in ("valid", "checked", "first_invalid_seq")} == {"valid": False, "checked": 0, "first_invalid_seq": 1}
    db.close()


def test_audit_orm_update_and_delete_blocked(env):
    client, ids, h, Session = env
    post_approval(client, ids["a"], h["admin_a"])
    db = Session()
    row = db.query(EnterpriseAuditEvent).first()
    row.action = "tampered"
    with pytest.raises(Exception):
        db.commit()
    db.rollback()
    db.delete(db.query(EnterpriseAuditEvent).first())
    with pytest.raises(Exception):
        db.commit()
    db.close()


def test_self_approval_rejected_and_audited(env):
    client, ids, h, Session = env
    aid = post_approval(client, ids["a"], h["owner_a"]).json()["id"]  # owner requests
    r = client.post(f"/api/v1/organizations/{ids['a']}/approvals/{aid}/grant", json=BIND, headers=h["owner_a"])
    assert r.status_code == 403 and r.json()["code"] == "self_approval_forbidden"
    r = client.post(f"/api/v1/organizations/{ids['a']}/approvals/{aid}/reject", json=BIND, headers=h["owner_a"])
    assert r.status_code == 403
    assert client.get(f"/api/v1/organizations/{ids['a']}/approvals/{aid}", headers=h["owner_a"]).json()["status"] == "pending"
    db = Session()
    assert db.query(EnterpriseAuditEvent).filter_by(action="approval.self_decision_denied").count() == 2
    db.close()


@pytest.mark.parametrize("field,value", [("operation", "deploy.other"), ("target_id", "rel-2"),
                                         ("target_type", "build"), ("artifact_digest", OTHER_DIGEST),
                                         ("policy_version", "iam.v0")])
def test_binding_mismatch_rejected(env, field, value):
    client, ids, h, Session = env
    aid = post_approval(client, ids["a"], h["admin_a"]).json()["id"]
    r = client.post(f"/api/v1/organizations/{ids['a']}/approvals/{aid}/grant", json={**BIND, field: value},
                    headers=h["owner_a"])
    assert r.status_code == 409 and r.json()["code"] == "approval_binding_mismatch" and field in r.json()["detail"]
    assert client.get(f"/api/v1/organizations/{ids['a']}/approvals/{aid}", headers=h["owner_a"]).json()["status"] == "pending"
    db = Session()
    assert db.query(EnterpriseAuditEvent).filter_by(action="approval.binding_mismatch").count() == 1
    db.close()


def test_grant_happy_path_audit_and_outbox_and_no_redecision(env):
    client, ids, h, Session = env
    aid = post_approval(client, ids["a"], h["admin_a"]).json()["id"]
    r = client.post(f"/api/v1/organizations/{ids['a']}/approvals/{aid}/grant", json={**BIND, "reason": "ok"}, headers=h["owner_a"])
    assert r.status_code == 200 and r.json()["status"] == "granted" and r.json()["decided_by"] is not None
    again = client.post(f"/api/v1/organizations/{ids['a']}/approvals/{aid}/reject", json=BIND, headers=h["owner_a"])
    assert again.status_code == 409 and again.json()["code"] == "approval_already_decided"
    db = Session()
    types = sorted(o.event_type for o in db.query(OutboxEvent).filter_by(organization_id=ids["a"]))
    assert types == ["aurora.approval.granted.v1", "aurora.approval.requested.v1"]
    assert all(o.published_at is None for o in db.query(OutboxEvent))
    db.close()


def test_reject_decision_is_audited(env):
    client, ids, h, _ = env
    aid = post_approval(client, ids["a"], h["admin_a"]).json()["id"]
    assert client.post(f"/api/v1/organizations/{ids['a']}/approvals/{aid}/reject", json=BIND, headers=h["owner_a"]).json()["status"] == "rejected"
    actions = [e["action"] for e in domain(client.get(f"/api/v1/organizations/{ids['a']}/audit-events", headers=h["owner_a"]).json()["items"])]
    assert actions[0] == "approval.rejected"


def test_rfc9457_error_shape_and_correlation_id(env):
    client, ids, h, _ = env
    r = client.get(f"/api/v1/organizations/{ids['a']}/approvals/does-not-exist",
                   headers={**h["owner_a"], "X-Correlation-ID": "corr-12345678"})
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/problem+json")
    assert r.headers["x-correlation-id"] == "corr-12345678"
    body = r.json()
    assert {"type", "title", "status", "detail", "instance", "correlation_id"} <= set(body)
    assert body["status"] == 404 and body["correlation_id"] == "corr-12345678"
    assert body["instance"].endswith("/approvals/does-not-exist")
    # validation errors
    v = client.get(f"/api/v1/organizations/{ids['a']}/audit-events?limit=0", headers=h["owner_a"])
    assert v.status_code == 422 and v.json()["code"] == "validation_error" and v.json()["errors"]
    # server mints an id when absent; hostile id is replaced
    assert client.get("/health").headers.get("x-correlation-id")
    bad = client.get(f"/api/v1/organizations/{ids['a']}/audit-events", headers={**h["owner_a"], "X-Correlation-ID": "bad id\t"})
    assert bad.headers["x-correlation-id"] != "bad id\t"


def test_legacy_error_shape_unchanged(env):
    client, ids, h, _ = env
    r = client.get(f"/api/companies/{ids['a']}/tasks", headers=h["owner_b"])
    assert r.status_code == 404 and "detail" in r.json() and "application/problem+json" not in r.headers["content-type"]


def test_cursor_pagination_audit(env):
    client, ids, h, Session = env
    db = Session()
    for i in range(5):
        append_audit_event(db, ids["a"], None, "x.event", "thing", i)
    db.commit(); db.close()
    url = f"/api/v1/organizations/{ids['a']}/audit-events"
    p1 = client.get(url + "?limit=2", headers=h["owner_a"]).json()
    p2 = client.get(url + f"?limit=2&cursor={p1['next_cursor']}", headers=h["owner_a"]).json()
    p3 = client.get(url + f"?limit=2&cursor={p2['next_cursor']}", headers=h["owner_a"]).json()
    items = [e for p in (p1, p2, p3) for e in p["items"]]
    seqs = [e["seq"] for e in items]
    assert seqs == sorted(set(seqs), reverse=True)  # strictly descending, no duplicates
    assert sum(e["action"] == "x.event" for e in items) == 5
    assert p3["next_cursor"] is None and p1["next_cursor"] and p2["next_cursor"]
    assert client.get(url + "?cursor=!!!", headers=h["owner_a"]).json()["code"] == "invalid_cursor"


def test_cursor_pagination_approvals(env):
    client, ids, h, _ = env
    for i in range(3):
        assert post_approval(client, ids["a"], h["admin_a"], key=f"key-0000000{i}").status_code == 201
    url = f"/api/v1/organizations/{ids['a']}/approvals"
    p1 = client.get(url + "?limit=2", headers=h["owner_a"]).json()
    p2 = client.get(url + f"?limit=2&cursor={p1['next_cursor']}", headers=h["owner_a"]).json()
    got = [a["id"] for a in p1["items"] + p2["items"]]
    assert len(got) == 3 and len(set(got)) == 3 and p2["next_cursor"] is None


def test_idempotency_replay_and_conflict(env):
    client, ids, h, Session = env
    first = post_approval(client, ids["a"], h["admin_a"], key="idem-key-0001")
    replay = post_approval(client, ids["a"], h["admin_a"], key="idem-key-0001")
    assert first.status_code == replay.status_code == 201
    assert replay.json() == first.json() and replay.headers["idempotent-replay"] == "true"
    db = Session()
    assert db.query(OutboxEvent).count() == 1 and db.query(EnterpriseAuditEvent).filter_by(action="approval.requested").count() == 1
    db.close()
    clash = post_approval(client, ids["a"], h["admin_a"], key="idem-key-0001", body={**BIND, "target_id": "other"})
    assert clash.status_code == 422 and clash.json()["code"] == "idempotency_key_reuse"
    missing = client.post(f"/api/v1/organizations/{ids['a']}/approvals", json=BIND, headers=h["admin_a"])
    assert missing.status_code == 428 and missing.json()["code"] == "idempotency_key_required"
    malformed = post_approval(client, ids["a"], h["admin_a"], key="bad key!")
    assert malformed.status_code == 400 and malformed.json()["code"] == "idempotency_key_invalid"
    stale = post_approval(client, ids["a"], h["admin_a"], key="idem-key-0002", body={**BIND, "policy_version": "iam.v0"})
    assert stale.status_code == 409 and stale.json()["code"] == "policy_version_mismatch"
