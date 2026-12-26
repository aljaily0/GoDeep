"""Verifier increment-2 findings: I2B-1..I2B-5, B6, plus principal normalisation (I2A-9)."""
import base64
import json
from datetime import timedelta

import pytest
from sqlalchemy import text

from app.enterprise_core import (
    decode_cursor, enforce_rls_role, relay_outbox_events_once, rls_role_problems, verify_approval,
)
from app.models import EnterpriseApproval, EnterpriseAuditEvent, Membership, OutboxEvent, Task, User, now_utc
from app.problem import ProblemError
from tests.test_enterprise_core import BIND, env, post_approval  # noqa: F401
from tests.test_enterprise_increment2 import FakeRedis, ORG, create_task


def _cur(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode() if not isinstance(obj, bytes) else obj).decode().rstrip("=")


# ---- B6
@pytest.mark.parametrize("raw", [b'{"after": Infinity}', b'{"after": -Infinity}', b'{"after": NaN}', b'{"after": true}',
                                 b'{"after": 1e3}', b'{"after": 1.5}', b'{"after": "7"}'])
def test_b6_cursor_rejects_non_integers_with_400(raw):
    with pytest.raises(ProblemError) as e:
        decode_cursor(_cur(raw))
    assert e.value.status_code == 400 and e.value.code == "invalid_cursor"
    assert decode_cursor(_cur({"after": 7})) == 7


def test_b6_cursor_over_http_is_400(env):
    client, ids, h, _ = env
    bad = _cur(b'{"after": Infinity}')
    assert client.get(ORG.format(ids["a"]) + f"/tasks?cursor={bad}", headers=h["owner_a"]).status_code == 400


# ---- I2B-4
def test_i2b4_reads_are_not_chained_but_writes_and_denials_are(env):
    client, ids, h, Session = env
    base = ORG.format(ids["a"])
    for _ in range(3):
        assert client.get(base + "/tasks", headers=h["viewer_a"]).status_code == 200
    db = Session()
    assert db.query(EnterpriseAuditEvent).filter_by(organization_id=ids["a"]).count() == 0
    assert client.get(base + "/audit-events", headers=h["viewer_a"]).status_code == 403
    create_task(client, ids["a"], h["admin_a"])
    actions = [r.action for r in db.query(EnterpriseAuditEvent).filter_by(organization_id=ids["a"])
               .order_by(EnterpriseAuditEvent.seq)]
    assert actions == ["authz.deny", "authz.allow", "task.created"]
    db.close()


# ---- I2B-2
def test_i2b2_operator_cannot_advance_task_assigned_to_other(env):
    client, ids, h, Session = env
    db = Session()
    from app.security import hash_password, make_token
    import jwt
    from app.config import settings
    from app.models import AuthSession
    op_user = User(email="op@t.local", full_name="op", password_hash=hash_password("x" * 14))
    db.add(op_user); db.flush()
    db.add(Membership(user_id=op_user.id, company_id=ids["a"], role="operator"))
    tok = make_token(op_user.id, op_user.token_version)
    sid = jwt.decode(tok, settings.jwt_secret, algorithms=[settings.jwt_algorithm])["sid"]
    db.add(AuthSession(session_id=sid, user_id=op_user.id, expires_at=now_utc() + timedelta(hours=1)))
    admin = db.query(User).filter_by(email="admin_a@t.local").one()
    from tests.task_state_helpers import make_task     # Phase 1: state is set through the fixture helper, not the guard
    other = make_task(db, company_id=ids["a"], title="theirs", status="approved", created_by=admin.id, assigned_to=admin.id)
    mine = make_task(db, company_id=ids["a"], title="mine", status="approved", created_by=admin.id, assigned_to=op_user.id)
    free = make_task(db, company_id=ids["a"], title="free", status="approved", created_by=admin.id)
    db.commit()
    hdr = {"Authorization": f"Bearer {tok}"}
    base = ORG.format(ids["a"]) + "/tasks/"
    r = client.post(base + f"{other.id}/start", headers=hdr)
    assert r.status_code == 403 and r.json()["code"] == "task_assigned_to_other"
    assert client.post(base + f"{mine.id}/start", headers=hdr).status_code == 200
    assert client.post(base + f"{free.id}/start", headers=hdr).status_code == 200
    assert client.post(base + f"{other.id}/start", headers=h["admin_a"]).status_code == 200  # admins unaffected
    db.close()


# ---- I2B-3
def test_i2b3_null_expiry_approval_is_expired_everywhere(env):
    client, ids, h, Session = env
    aid = post_approval(client, ids["a"], h["admin_a"]).json()["id"]
    db = Session()
    db.get(EnterpriseApproval, aid).expires_at = None
    db.commit()
    assert verify_approval(db, ids["a"], aid, BIND) == "not_granted"      # pending, still refused
    row = db.get(EnterpriseApproval, aid)
    row.status = "granted"; db.commit()
    assert verify_approval(db, ids["a"], aid, BIND) == "expired"
    db.close()
    r = client.post(ORG.format(ids["a"]) + f"/approvals/{aid}/grant", json=BIND, headers=h["owner_a"])
    assert r.status_code == 409


def test_i2b3_backfill_migration_sql_sqlite():
    from sqlalchemy import create_engine
    e = create_engine("sqlite://")
    with e.begin() as c:
        c.execute(text("CREATE TABLE enterprise_approvals (id text, created_at text, expires_at text)"))
        c.execute(text("INSERT INTO enterprise_approvals VALUES ('a','2026-01-01 00:00:00',NULL)"))
        c.execute(text("UPDATE enterprise_approvals SET expires_at = datetime(created_at, '+24 hours') "
                       "WHERE expires_at IS NULL"))
        assert c.execute(text("SELECT expires_at FROM enterprise_approvals")).scalar() == "2026-01-02 00:00:00"


# ---- I2B-5 (ordering and no locks across I/O); PostgreSQL covers the advisory-lock path
def test_i2b5_relay_publishes_in_order_and_marks_prefix_on_failure(env):
    client, ids, h, Session = env
    tid = create_task(client, ids["a"], h["admin_a"]).json()["id"]
    post_approval(client, ids["a"], h["admin_a"])

    class Dies(FakeRedis):
        def xadd(self, stream, fields, **kw):
            if len(self.sent) == 1:
                raise ConnectionError("down")
            super().xadd(stream, fields, **kw)

    db, r = Session(), Dies()
    with pytest.raises(ConnectionError):
        relay_outbox_events_once(db, r)
    assert [f["event_type"] for _, f in r.sent] == ["aurora.task.created.v1"]
    pending = db.query(OutboxEvent).filter(OutboxEvent.published_at.is_(None)).all()
    assert [e.event_type for e in pending] == ["aurora.approval.requested.v1"]   # prefix marked, rest retried
    ok = FakeRedis()
    assert relay_outbox_events_once(db, ok) == 1 and relay_outbox_events_once(db, ok) == 0
    db.close()


def test_i2b5_second_relay_does_not_publish_concurrently(env):
    client, ids, h, Session = env
    create_task(client, ids["a"], h["admin_a"])
    db1, db2 = Session(), Session()
    if db1.get_bind().dialect.name != "postgresql":
        pytest.skip("advisory lock is PostgreSQL-only")
    results = {}

    class Slow(FakeRedis):
        def xadd(self, stream, fields, **kw):
            results["second"] = relay_outbox_events_once(db2, FakeRedis())   # while first relay is mid-publish
            super().xadd(stream, fields, **kw)

    assert relay_outbox_events_once(db1, Slow()) == 1
    assert results["second"] == 0
    db1.close(); db2.close()


# ---- I2B-1
def test_i2b1_rls_role_check(env):
    client, ids, h, Session = env
    db = Session()
    bind = db.get_bind()
    if bind.dialect.name != "postgresql":
        with bind.connect() as c:
            assert rls_role_problems(c) == []
        assert enforce_rls_role(bind, "production") == []
        db.close()
        return
    with bind.connect() as c:
        problems = rls_role_problems(c)          # the test container role is a superuser
        assert "superuser" in problems
    with pytest.raises(RuntimeError):
        enforce_rls_role(bind, "production")
    assert enforce_rls_role(bind, "development") == problems     # warns only
    with bind.connect() as c:                    # a plain role passes
        c.execute(text("CREATE ROLE rls_probe_role NOSUPERUSER NOBYPASSRLS"))
        c.execute(text("SET ROLE rls_probe_role"))
        assert rls_role_problems(c) == []
        c.rollback()
    db.close()
