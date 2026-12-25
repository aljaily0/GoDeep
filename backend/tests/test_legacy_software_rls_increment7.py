"""Increment 7: legacy software-factory routes (`/api/companies/{id}/software-projects/...`) on the IAM permission
engine and the RLS-scoped session.

Every test runs on in-memory SQLite and, with TEST_DATABASE_URL, on PostgreSQL (`env` fixture of
test_enterprise_core). The role test additionally wires get_db to a NOSUPERUSER NOBYPASSRLS role.
"""
from datetime import timedelta

import jwt
import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from sqlalchemy import create_engine

from app.api import app
from app.config import settings
from app.db import get_db
from app.enterprise_core import RLS_PROTECTED_TABLES, enforce_rls_role, rls_policy_problems, rls_role_problems
from app.iam import effective_permissions
from app.models import AuditLog, AuthSession, EnterpriseAuditEvent, Membership, User, now_utc
from app.security import hash_password, make_token
from tests.test_enterprise_core import env  # noqa: F401  (fixture)
from tests.test_persistence_increment4 import _make_app_role

SW = "/api/companies/{c}/software-projects"
DENIED = "ليست لديك الصلاحية المطلوبة"
NOT_FOUND = "الشركة غير موجودة"
SOFTWARE_TABLES = ("software_projects", "software_tasks", "software_task_runs", "software_task_run_events",
                   "software_repair_attempts", "software_repair_cycle_reports")


def _add_operator(Session, org):
    db = Session()
    u = User(email="operator_a@t.local", full_name="operator_a", password_hash=hash_password("x" * 14))
    db.add(u); db.flush()
    db.add(Membership(user_id=u.id, company_id=org, role="operator"))
    tok = make_token(u.id, u.token_version)
    sid = jwt.decode(tok, settings.jwt_secret, algorithms=[settings.jwt_algorithm])["sid"]
    db.add(AuthSession(session_id=sid, user_id=u.id, expires_at=now_utc() + timedelta(hours=1)))
    db.commit(); db.close()
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture
def sw(env):  # noqa: F811
    client, ids, h, Session = env
    h = {**h, "operator_a": _add_operator(Session, ids["a"])}
    return client, ids, h, Session


def seed_chain(client, org, hdrs, tag="x"):
    """project -> task -> run (awaiting approval) through the real HTTP API; returns ids."""
    r = client.post(SW.format(c=org), json={"name": f"Proj {tag}", "objective": "obj", "requirements": ["r1", " "]}, headers=hdrs)
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    r = client.post(f"{SW.format(c=org)}/{pid}/tasks", json={"title": f"Task {tag}", "role": "qa"}, headers=hdrs)
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    r = client.post(f"{SW.format(c=org)}/{pid}/tasks/{tid}/runs", json={"request_id": f"req-{tag}-0001"}, headers=hdrs)
    assert r.status_code == 201, r.text
    return pid, tid, r.json()["id"]


def audit_actions(Session, org):
    db = Session()
    try:
        return [e.action for e in db.query(EnterpriseAuditEvent).filter_by(organization_id=org).order_by(EnterpriseAuditEvent.seq)]
    finally:
        db.close()


# ----------------------------------------------------------------------------- (a) behaviour unchanged, authorized
def test_authorized_flow_unchanged_shapes_and_status_codes(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    base = SW.format(c=a)
    r = client.post(base, json={"name": "  Alpha ", "objective": " goal ", "requirements": ["r1", " ", "r2"]}, headers=h["manager_a"])
    assert r.status_code == 201
    p = r.json()
    assert set(p) == {"id", "name", "objective", "status", "requirements", "created_by", "created_at", "updated_at"}
    assert p["name"] == "Alpha" and p["objective"] == "goal" and p["requirements"] == ["r1", "r2"] and p["status"] == "planning"
    pid = p["id"]
    # every role (incl. viewer and operator) can read
    for who in ("owner_a", "admin_a", "manager_a", "operator_a", "viewer_a"):
        r = client.get(base, headers=h[who])
        assert r.status_code == 200 and [x["id"] for x in r.json()["items"]] == [pid], who
        assert client.get(f"{base}/{pid}/tasks", headers=h[who]).status_code == 200
    # starter plan: 8 tasks, 409 on repeat
    r = client.post(f"{base}/{pid}/plan", headers=h["admin_a"])
    assert r.status_code == 201
    body = r.json()
    assert body["project_id"] == pid and body["executed"] is False and len(body["items"]) == 8
    assert client.post(f"{base}/{pid}/plan", headers=h["admin_a"]).status_code == 409
    # manual task, status patch incl. dependency rule
    r = client.post(f"{base}/{pid}/tasks", json={"title": "Manual", "role": "backend", "priority": "high"}, headers=h["owner_a"])
    assert r.status_code == 201 and r.json()["priority"] == "high" and r.json()["status"] == "backlog"
    first, second = body["items"][0]["id"], body["items"][1]["id"]
    r = client.patch(f"{base}/{pid}/tasks/{first}", json={"status": "in_progress"}, headers=h["manager_a"])
    assert r.status_code == 200 and r.json()["status"] == "in_progress"
    # task 2 depends on task 1 (plan template): cannot be 'done' before its dependency
    deps = body["items"][1]["dependencies"]
    if deps:
        assert client.patch(f"{base}/{pid}/tasks/{second}", json={"status": "done"}, headers=h["manager_a"]).status_code == 409
    assert client.patch(f"{base}/{pid}/tasks/{first}", json={"status": "bogus"}, headers=h["manager_a"]).status_code == 422
    # run request: 201, idempotent replay returns the same run, approval flow
    pid2, tid, _ = seed_chain(client, a, h["owner_a"], "run")
    rr = client.post(f"{base}/{pid2}/tasks/{tid}/runs", json={"request_id": "req-run-0001"}, headers=h["owner_a"])
    assert rr.status_code == 201
    run = rr.json()            # replay of the same request id by the same requester returns the existing run
    assert run["status"] == "awaiting_approval" and run["execution_mode"] == "isolated_worker_required"
    run_id = run["id"]
    # different requester replaying the same request id: 409
    assert client.post(f"{base}/{pid2}/tasks/{tid}/runs", json={"request_id": "req-run-0001"}, headers=h["manager_a"]).status_code == 409
    assert client.post(f"{base}/{pid2}/runs/{run_id}/approve", json={"approval_note": "ok"}, headers=h["admin_a"]).status_code == 422
    # self-approval: the requester (owner of a multi-member org) is refused, the run stays awaiting approval
    r = client.post(f"{base}/{pid2}/runs/{run_id}/approve", json={"approval_note": "my own run"}, headers=h["owner_a"])
    assert r.status_code == 403
    _db = Session()
    try:
        assert _db.query(AuditLog).filter_by(company_id=a, action="software_task.run_self_approval_denied").count() == 1
    finally:
        _db.close()
    r = client.post(f"{base}/{pid2}/runs/{run_id}/approve", json={"approval_note": "reviewed by admin"}, headers=h["admin_a"])
    assert r.status_code == 200 and r.json()["status"] == "approved_waiting_for_worker"
    assert client.post(f"{base}/{pid2}/runs/{run_id}/approve", json={"approval_note": "reviewed again"}, headers=h["admin_a"]).status_code == 409
    r = client.get(f"{base}/{pid2}/runs", headers=h["viewer_a"])
    assert r.status_code == 200 and r.json()["pagination"] == {"limit": 50, "offset": 0, "total": 1, "has_more": False}
    r = client.get(f"{base}/{pid2}/runs/{run_id}/events", headers=h["viewer_a"])
    assert r.status_code == 200 and [e["event_type"] for e in r.json()["items"]] == ["run_requested", "run_approved"]
    assert client.get(f"{base}/{pid2}/runs/{run_id}/test-result", headers=h["viewer_a"]).json()["status"] == "not_available"
    assert client.get(f"{base}/{pid2}/quality-metrics", headers=h["viewer_a"]).status_code == 200
    # repair evidence + report
    r = client.post(f"{base}/{pid2}/repair-attempts", json={"run_id": str(run_id), "attempt": 1, "outcome": "improved"}, headers=h["manager_a"])
    assert r.status_code == 201 and r.json()["promotion_allowed"] is False
    assert client.post(f"{base}/{pid2}/repair-attempts", json={"run_id": str(run_id), "attempt": 1}, headers=h["manager_a"]).status_code == 409
    r = client.get(f"{base}/{pid2}/repair-attempts", headers=h["viewer_a"])
    assert r.status_code == 200 and r.json()["pagination"]["total"] == 1 and "metrics" in r.json()
    r = client.post(f"{base}/{pid2}/runs/{run_id}/repair-report", json={"cycle_result": {"status": "failed"}}, headers=h["manager_a"])
    assert r.status_code == 201 and r.json()["created"] is True
    r = client.post(f"{base}/{pid2}/runs/{run_id}/repair-report", json={"cycle_result": {"status": "failed"}}, headers=h["manager_a"])
    assert r.status_code == 201 and r.json()["created"] is False
    r = client.get(f"{base}/{pid2}/runs/{run_id}/repair-report", headers=h["viewer_a"])
    assert r.status_code == 200 and "report" in r.json() and r.json()["human_review_required"] is True
    assert client.get(f"{base}/{pid2}/runs/{run_id + 99}/repair-report", headers=h["viewer_a"]).status_code == 404
    # unknown project inside the own company stays 404 (legacy message)
    r = client.get(f"{base}/99999/tasks", headers=h["owner_a"])
    assert r.status_code == 404 and r.json() == {"detail": "المشروع البرمجي غير موجود"}
    # unauthenticated: still 401
    assert client.get(base).status_code == 401


# ----------------------------------------------------------------------------- (b) unauthorized roles -> 403
def test_read_only_and_operator_roles_get_403_on_every_write_route(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    pid, tid, rid = seed_chain(client, a, h["owner_a"], "w")
    base = f"{SW.format(c=a)}"
    writes = [
        ("post", base, {"name": "Nope"}),
        ("post", f"{base}/{pid}/plan", None),
        ("post", f"{base}/{pid}/tasks", {"title": "Nope"}),
        ("patch", f"{base}/{pid}/tasks/{tid}", {"status": "done"}),
        ("post", f"{base}/{pid}/tasks/{tid}/runs", {"request_id": "req-nope-0001"}),
        ("post", f"{base}/{pid}/repair-attempts", {"run_id": str(rid), "attempt": 1}),
        ("post", f"{base}/{pid}/runs/{rid}/repair-report", {"cycle_result": {}}),
        ("post", f"{base}/{pid}/runs/{rid}/approve", {"approval_note": "not allowed"}),
    ]
    for who in ("viewer_a", "operator_a"):
        for method, url, body in writes:
            r = getattr(client, method)(url, json=body, headers=h[who]) if body is not None else getattr(client, method)(url, headers=h[who])
            assert r.status_code == 403, (who, method, url, r.text)
            assert r.json() == {"detail": DENIED}
    # nothing was written by the denied calls
    assert len(client.get(base, headers=h["owner_a"]).json()["items"]) == 1
    assert client.get(f"{base}/{pid}/runs", headers=h["owner_a"]).json()["pagination"]["total"] == 1
    assert client.get(f"{base}/{pid}/runs/{rid}/events", headers=h["owner_a"]).json()["pagination"]["total"] == 1
    # the engine chained the denials (authz.deny) in the tenant audit chain
    actions = audit_actions(Session, a)
    assert actions.count("authz.deny") == 2 * len(writes)
    assert "authz.allow" in actions        # the owner's writes


def test_permissions_in_iam_policy():
    for role in ("owner", "admin", "manager"):
        assert {"software.read", "software.write"} <= set(effective_permissions(role))
    for role in ("operator", "viewer"):
        assert "software.read" in effective_permissions(role) and "software.write" not in effective_permissions(role)
    assert effective_permissions("custom-role") == ()


# ----------------------------------------------------------------------------- (c) cross-tenant isolation
def test_cross_tenant_access_is_404_and_returns_zero_rows(sw):
    client, ids, h, Session = sw
    a, b = ids["a"], ids["b"]
    pa, ta, ra = seed_chain(client, a, h["owner_a"], "a")
    pb, tb, rb = seed_chain(client, b, h["owner_b"], "b")
    ba, bb = SW.format(c=a), SW.format(c=b)
    # B's owner is not a member of A: every route answers 404 (existence not disclosed), body unchanged from legacy
    probes = [("get", ba, None), ("post", ba, {"name": "Intruder"}), ("get", f"{ba}/{pa}/tasks", None),
              ("post", f"{ba}/{pa}/plan", None), ("post", f"{ba}/{pa}/tasks", {"title": "Intruder"}),
              ("patch", f"{ba}/{pa}/tasks/{ta}", {"status": "done"}),
              ("post", f"{ba}/{pa}/tasks/{ta}/runs", {"request_id": "req-evil-0001"}),
              ("get", f"{ba}/{pa}/runs", None), ("get", f"{ba}/{pa}/runs/{ra}/events", None),
              ("get", f"{ba}/{pa}/runs/{ra}/test-result", None), ("get", f"{ba}/{pa}/quality-metrics", None),
              ("get", f"{ba}/{pa}/repair-attempts", None), ("get", f"{ba}/{pa}/runs/{ra}/repair-report", None),
              ("post", f"{ba}/{pa}/runs/{ra}/approve", {"approval_note": "intruder approval"}),
              ("post", f"{ba}/{pa}/repair-attempts", {"run_id": str(ra), "attempt": 1}),
              ("post", f"{ba}/{pa}/runs/{ra}/repair-report", {"cycle_result": {}})]
    for method, url, body in probes:
        r = getattr(client, method)(url, json=body, headers=h["owner_b"]) if body is not None else getattr(client, method)(url, headers=h["owner_b"])
        assert r.status_code == 404, (method, url, r.text)
        assert r.json() == {"detail": NOT_FOUND}
    # B's own company id with A's ids: the project/run do not exist there -> 404, never A's rows
    for method, url, body in [("get", f"{bb}/{pa}/tasks", None), ("get", f"{bb}/{pa}/runs", None),
                              ("get", f"{bb}/{pb}/runs/{ra}/events", None), ("get", f"{bb}/{pb}/runs/{ra}/test-result", None),
                              ("post", f"{bb}/{pb}/runs/{ra}/approve", {"approval_note": "cross tenant"}),
                              ("patch", f"{bb}/{pb}/tasks/{ta}", {"status": "done"}),
                              ("post", f"{bb}/{pb}/tasks/{ta}/runs", {"request_id": "req-evil-0002"})]:
        r = getattr(client, method)(url, json=body, headers=h["owner_b"]) if body is not None else getattr(client, method)(url, headers=h["owner_b"])
        assert r.status_code == 404, (method, url, r.text)
    # lists show only own rows; A's data is untouched
    assert [x["name"] for x in client.get(bb, headers=h["owner_b"]).json()["items"]] == ["Proj b"]
    assert [x["name"] for x in client.get(ba, headers=h["owner_a"]).json()["items"]] == ["Proj a"]
    r = client.get(f"{ba}/{pa}/runs/{ra}/events", headers=h["owner_a"])
    assert [e["event_type"] for e in r.json()["items"]] == ["run_requested"]
    r = client.get(f"{ba}/{pa}/runs", headers=h["owner_a"]).json()
    assert r["items"][0]["status"] == "awaiting_approval"
    # a member of A with a manager role cannot reach B either
    assert client.get(bb, headers=h["manager_a"]).status_code == 404
    # no authz event was written into the chain of the organization the outsider probed
    assert "authz.deny" not in audit_actions(Session, a)


# ----------------------------------------------------------------------------- (d) PostgreSQL, NOBYPASSRLS role
@pytest.fixture
def sw_role(sw):
    client, ids, h, OwnerSession = sw
    owner_engine = OwnerSession.kw["bind"]
    if owner_engine.dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL (TEST_DATABASE_URL)")
    role, url = _make_app_role(owner_engine)
    app_engine = create_engine(url)
    AppSession = sessionmaker(bind=app_engine, autoflush=False, expire_on_commit=False)
    set_config_calls = []

    @event.listens_for(app_engine, "before_cursor_execute")
    def _capture(conn, cursor, statement, parameters, context, executemany):
        if "set_config" in statement:
            set_config_calls.append(parameters.get("v") if isinstance(parameters, dict) else None)

    def override():
        s = AppSession()
        try:
            yield s
        finally:
            s.close()
    app.dependency_overrides[get_db] = override
    yield client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role, set_config_calls
    app_engine.dispose()
    with owner_engine.begin() as c:
        c.execute(text(f"DROP OWNED BY {role}"))
        c.execute(text(f"DROP ROLE {role}"))


def test_pg_software_routes_as_nosuperuser_role_and_db_enforced_isolation(sw_role):
    client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role, set_config_calls = sw_role
    a, b = ids["a"], ids["b"]
    with app_engine.connect() as c:
        assert c.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one() == (False, False)
        assert rls_role_problems(c) == []
        # all six software tables are in the production startup check and pass it
        assert set(SOFTWARE_TABLES) <= set(RLS_PROTECTED_TABLES)
        assert rls_policy_problems(c) == []
    assert enforce_rls_role(app_engine, "production") == []

    # --- the routes work for both tenants through the app role (inserts pass WITH CHECK, reads/updates use RLS) ---
    chains = {}
    for org, who, tag in ((a, "owner_a", "a"), (b, "owner_b", "b")):
        chains[org] = seed_chain(client, org, h[who], tag)
        pid, tid, rid = chains[org]
        base = SW.format(c=org)
        approver = "admin_a" if org == a else who      # self-approval is refused in a multi-member org
        assert client.post(f"{base}/{pid}/runs/{rid}/approve", json={"approval_note": "approved in pg"}, headers=h[approver]).status_code == 200
        assert client.post(f"{base}/{pid}/repair-attempts", json={"run_id": str(rid), "attempt": 1}, headers=h[who]).status_code == 201
        assert client.post(f"{base}/{pid}/runs/{rid}/repair-report", json={"cycle_result": {"status": "failed"}}, headers=h[who]).status_code == 201
        assert client.get(f"{base}/{pid}/runs/{rid}/events", headers=h[who]).json()["pagination"]["total"] == 2
    # authorization and cross-tenant behaviour hold under the role as well
    assert client.post(SW.format(c=a), json={"name": "x1"}, headers=h["viewer_a"]).status_code == 403
    assert client.get(SW.format(c=a), headers=h["owner_b"]).status_code == 404
    assert client.get(f"{SW.format(c=b)}/{chains[a][0]}/runs", headers=h["owner_b"]).status_code == 404
    # the request sessions really set the org context (transaction-local setting) for the tenant they serve
    assert {str(a), str(b)} <= set(set_config_calls)

    # --- the DATABASE blocks cross-tenant access with the app-layer filter removed ------------------------------
    owner = OwnerSession()
    for table in SOFTWARE_TABLES:
        assert owner.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :o"), {"o": b}).scalar() > 0, table
    owner.close()
    from app.enterprise_core import set_rls_org
    db = AppSession()
    set_rls_org(db, a)                       # request scoped to A, "forgot" the company filter
    for table in SOFTWARE_TABLES:
        assert db.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :o"), {"o": b}).scalar() == 0, table
        total = db.execute(text(f"SELECT count(*) FROM {table}")).scalar()
        assert total == db.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :o"), {"o": a}).scalar() > 0, table
    assert db.execute(text("UPDATE software_projects SET name = 'hijack' WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("UPDATE software_task_runs SET status = 'approved_waiting_for_worker' WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("DELETE FROM software_tasks WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("DELETE FROM software_repair_cycle_reports WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("UPDATE software_projects SET name = 'mine' WHERE company_id = :o"), {"o": a}).rowcount > 0
    db.rollback()
    set_rls_org(db, a)
    with pytest.raises(DBAPIError, match="row-level security"):
        db.execute(text("INSERT INTO software_projects (company_id, name, objective, status, requirements_json, created_by, "
                        "created_at, updated_at) SELECT :b, 'planted', '', 'planning', '[]', id, now(), now() FROM users LIMIT 1"),
                   {"b": b})
    db.rollback(); db.close()
    owner = OwnerSession()
    assert owner.execute(text("SELECT count(*) FROM software_projects WHERE name IN ('hijack','planted')")).scalar() == 0
    owner.close()
    # an unscoped session is STRICT since 0041 (no rows); only the explicit system scope (worker) sees all
    from app.rls_system import system_scope
    db = AppSession()
    assert db.execute(text("SELECT count(DISTINCT company_id) FROM software_projects")).scalar() == 0
    db.rollback()
    with system_scope(db, "system_test"):
        assert db.execute(text("SELECT count(DISTINCT company_id) FROM software_projects")).scalar() == 2
    db.rollback(); db.close()


def test_pg_migration_0030_policies_present(sw):
    client, ids, h, Session = sw
    engine = Session.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL (TEST_DATABASE_URL)")
    with engine.connect() as c:
        rows = {r[0]: (r[1], r[2]) for r in c.execute(text(
            "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = ANY(:t)"), {"t": list(SOFTWARE_TABLES)})}
        pols = {r[0] for r in c.execute(text(
            "SELECT tablename FROM pg_policies WHERE policyname = 'tenant_isolation' AND tablename = ANY(:t)"), {"t": list(SOFTWARE_TABLES)})}
    assert rows == {t: (True, True) for t in SOFTWARE_TABLES} and pols == set(SOFTWARE_TABLES)
