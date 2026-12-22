"""Strict (fail-closed) RLS, migration 0041 (docs/01-architecture/data-architecture/STRICT_RLS.md).

PostgreSQL tests run as a real NOSUPERUSER NOBYPASSRLS role (fixture `role_env`); the SQLite tests cover the helper API.
"""
import re
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.enterprise_core import RLS_PROTECTED_TABLES, append_audit_event, set_rls_org
from app.kernel_stores import KernelStores
from app.models import Membership, Task, User
from app.rls_system import SYSTEM_REASONS, mark_system, set_rls_user, system_scope, system_session
from app.security import hash_password
from tests.test_enterprise_core import env, post_approval  # noqa: F401  (env is a fixture)
from tests.test_enterprise_increment2 import create_task
from tests.test_kernel_integration import run
from tests.test_persistence_increment4 import role_env  # noqa: F401  (fixture, PostgreSQL only)

APP_DIR = Path(__file__).resolve().parents[1] / "app"
RLS = "row-level security"


def _count(db, table):
    return db.execute(text(f"SELECT count(*) FROM {table}")).scalar()


@pytest.fixture
def seeded(role_env):
    """Every tenant gets rows through REAL requests (tasks, approvals, audit, outbox, idempotency, kernel runs) plus
    kernel switches/allow-lists and an invitation written by the owner role."""
    client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role = role_env
    a, b = ids["a"], ids["b"]
    ods = OwnerSession()
    seed = {}
    for name, org in (("a", a), ("b", b)):
        uid = ods.query(Membership).filter_by(company_id=org, role="owner").first().user_id
        from tests.task_state_helpers import make_task
        t = make_task(ods, company_id=org, title=f"seed {name}", status="approved", created_by=uid); seed[name] = (t.id, uid)
    stranger = User(email="stranger@t.local", full_name="s", password_hash=hash_password("x" * 14))
    ods.add(stranger); ods.flush(); seed["stranger"] = stranger.id
    ods.execute(text("INSERT INTO membership_invitations (company_id, email, role, token_hash, status, expires_at, created_at) "
                     "VALUES (:c, 'new@t.local', 'viewer', :h, 'pending', now() + interval '1 day', now())"),
                {"c": b, "h": "f" * 64})
    ods.commit(); ods.close()
    for org, who in ((a, "admin_a"), (b, "owner_b")):
        assert create_task(client, org, h[who], key=f"seed-task-{org}").status_code == 201
        assert post_approval(client, org, h[who], key=f"appr-{org}-0001").status_code == 201
        r = run(client, org, h[who], seed["a" if org == a else "b"][0], key=f"run-{org}-000001")
        assert r.status_code == 201, r.text
    owner_stores = KernelStores(sessionmaker(bind=owner_engine, expire_on_commit=False))
    owner_stores.allowlists.put(str(a), frozenset({"x.read"})); owner_stores.allowlists.put(str(b), frozenset({"y.read"}))
    owner_stores.kill_switches.set_tenant(str(a), True); owner_stores.kill_switches.set_tenant(str(b), True)
    owner_stores.kill_switches.set_global(True)
    return role_env, seed


def test_pg_unset_org_sees_no_rows_and_writes_nothing_on_every_protected_table(seeded):
    (client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role), seed = seeded
    a, b = ids["a"], ids["b"]
    owner = OwnerSession()
    totals = {t: _count(owner, t) for t in RLS_PROTECTED_TABLES}
    owner.close()
    populated = {t for t, n in totals.items() if n}
    assert {"tasks", "memberships", "enterprise_approvals", "enterprise_audit_events", "outbox_events",
            "idempotency_records", "kernel_agent_executions", "kernel_kill_switches", "kernel_tenant_allowlists",
            "membership_invitations"} <= populated, populated
    db = AppSession()
    for table in RLS_PROTECTED_TABLES:
        visible = _count(db, table)
        # the ONLY thing an unscoped session may read is the platform-wide kill switch row
        assert visible == (1 if table == "kernel_kill_switches" else 0), (table, visible)
        assert db.execute(text(f"SELECT count(*) FROM {table}")).scalar() == visible
        db.rollback()
    # writes: UPDATE/DELETE reach no row, INSERT is rejected by the policy
    assert db.execute(text("UPDATE tasks SET title = 'x'")).rowcount == 0
    assert db.execute(text("DELETE FROM tasks")).rowcount == 0
    assert db.execute(text("UPDATE enterprise_approvals SET status = status")).rowcount == 0
    assert db.execute(text("UPDATE outbox_events SET attempts = attempts")).rowcount == 0
    assert db.execute(text("UPDATE kernel_tenant_allowlists SET tools_json = '[]'")).rowcount == 0
    assert db.execute(text("UPDATE kernel_kill_switches SET active = false")).rowcount == 0
    assert db.execute(text("DELETE FROM kernel_kill_switches")).rowcount == 0
    db.rollback()
    for sql in ("INSERT INTO tasks (company_id, title, created_by, status, priority, description) "
                "SELECT :a, 'planted', id, 'pending', 'low', '' FROM users LIMIT 1",
                "INSERT INTO kernel_tenant_allowlists VALUES (:s, '[]', 1, now())",
                "INSERT INTO kernel_kill_switches VALUES ('global', 'planted', false, now())",
                "INSERT INTO kernel_kill_switches VALUES ('tenant', :s, false, now())"):
        with pytest.raises(DBAPIError, match=RLS):
            db.execute(text(sql), {"a": a, "s": str(a)})
        db.rollback()
    with pytest.raises(DBAPIError, match=RLS):
        append_audit_event(db, a, None, "forged.event", "x", 1)
    db.rollback()
    db.add(Membership(user_id=seed["stranger"], company_id=a, role="viewer"))
    with pytest.raises(DBAPIError, match=RLS):
        db.flush()
    db.rollback(); db.close()
    owner = OwnerSession()
    assert owner.query(Task).filter(Task.title.in_(["x", "planted"])).count() == 0
    owner.close()


def test_pg_org_scope_sees_only_that_org_and_other_org_is_rejected(seeded):
    (client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role), seed = seeded
    a, b = ids["a"], ids["b"]
    tenant_col = {"tasks": "company_id", "memberships": "company_id", "enterprise_approvals": "organization_id",
                  "enterprise_audit_events": "organization_id", "outbox_events": "organization_id",
                  "idempotency_records": "organization_id", "kernel_agent_executions": "organization_id"}
    owner = OwnerSession()
    for table, col in tenant_col.items():
        assert owner.execute(text(f"SELECT count(*) FROM {table} WHERE {col} = :o"), {"o": b}).scalar() > 0, table
    owner.close()
    db = AppSession()
    set_rls_org(db, a)
    for table, col in tenant_col.items():
        total = _count(db, table)
        assert total == db.execute(text(f"SELECT count(*) FROM {table} WHERE {col} = :o"), {"o": a}).scalar() > 0, table
        assert db.execute(text(f"SELECT count(*) FROM {table} WHERE {col} = :o"), {"o": b}).scalar() == 0, table
    assert db.execute(text("UPDATE tasks SET title = 'h' WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("SELECT count(*) FROM membership_invitations")).scalar() == 0     # B's invitation
    # the global kill-switch row stays readable, tenant rows are only the own tenant's
    assert sorted(r[0] for r in db.execute(text("SELECT scope || ':' || tenant_id FROM kernel_kill_switches"))) == [
        "global:", f"tenant:{a}"]
    assert [r[0] for r in db.execute(text("SELECT tenant_id FROM kernel_tenant_allowlists"))] == [str(a)]
    # ... and it cannot be deleted or rewritten by a tenant session
    assert db.execute(text("DELETE FROM kernel_kill_switches WHERE scope = 'global'")).rowcount == 0
    assert db.execute(text("UPDATE kernel_kill_switches SET active = false WHERE scope = 'global'")).rowcount == 0
    db.rollback()
    set_rls_org(db, a)
    with pytest.raises(DBAPIError, match=RLS):
        db.execute(text("INSERT INTO kernel_kill_switches VALUES ('global', '', false, now())"))
    db.rollback()
    set_rls_org(db, a)
    with pytest.raises(DBAPIError, match=RLS):
        db.execute(text("INSERT INTO kernel_kill_switches VALUES ('tenant', :b, false, now())"), {"b": str(b)})
    db.rollback(); db.close()


def test_pg_memberships_visible_to_authenticated_user_only(seeded):
    (client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role), seed = seeded
    a = ids["a"]
    owner_a = seed["a"][1]
    db = AppSession()
    assert _count(db, "memberships") == 0
    set_rls_user(db, owner_a)
    assert [r[0] for r in db.execute(text("SELECT user_id FROM memberships"))] == [owner_a]
    # an authenticated user can never create or alter ANOTHER user's membership
    db.add(Membership(user_id=seed["stranger"], company_id=a, role="viewer"))
    with pytest.raises(DBAPIError, match=RLS):
        db.flush()
    db.rollback()
    set_rls_user(db, owner_a)
    assert db.execute(text("UPDATE memberships SET role = 'owner' WHERE user_id <> :u"), {"u": owner_a}).rowcount == 0
    db.rollback(); db.close()


def test_pg_system_scope_works_only_through_the_helper_and_is_transaction_local(seeded):
    (client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role), seed = seeded
    owner = OwnerSession()
    n_tasks = _count(owner, "tasks"); n_invitations = _count(owner, "membership_invitations")
    owner.close()
    db = AppSession()
    assert _count(db, "tasks") == 0
    with system_scope(db, "system_test"):
        assert _count(db, "tasks") == n_tasks > 0
        assert _count(db, "membership_invitations") == n_invitations > 0
    assert _count(db, "tasks") == 0                    # cleared on exit, same session
    with pytest.raises(ValueError):
        mark_system(db, "made.up.reason")
    with pytest.raises(ValueError):
        with system_scope(db, ""):
            pass
    db.rollback(); db.close()
    # a job session sees everything at every transaction and the flag dies with the session
    with system_session("system_test", AppSession) as sdb:
        assert _count(sdb, "tasks") == n_tasks
        sdb.commit()
        assert _count(sdb, "tasks") == n_tasks         # re-applied at the next transaction (relay loop commits)
        sdb.execute(text("UPDATE tasks SET title = title"))
        sdb.rollback()
    # raw SQL on a pooled connection that served a system session carries no residue
    with app_engine.connect() as c:
        assert c.execute(text("SELECT coalesce(current_setting('app.rls_system', true), '')")).scalar() in ("", "off")
        assert c.execute(text("SELECT count(*) FROM tasks")).scalar() == 0
    # an UNMARKED session cannot turn the flag on through the ORM/session layer: it is not request-settable
    plain = AppSession()
    assert "rls_system" not in plain.info and _count(plain, "tasks") == 0
    plain.close()


def test_pg_request_cannot_enable_the_system_scope(seeded):
    (client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role), seed = seeded
    a, b = ids["a"], ids["b"]
    hostile = {**h["owner_a"], "X-RLS-System": "on", "X-Rls-Org": str(b), "app.rls_system": "on"}
    # cross-tenant request stays 404 whatever the request carries
    assert client.get(f"/api/v1/organizations/{b}/tasks", headers=hostile, params={"rls_system": "on", "org": b}).status_code == 404
    r = client.get(f"/api/v1/organizations/{a}/tasks", headers=hostile)
    assert r.status_code == 200
    # no application module other than app/rls_system.py ever writes the flag
    offenders = [p.name for p in APP_DIR.glob("*.py") if p.name != "rls_system.py"
                 and re.search(r"['\"]app\.rls_system['\"]|RLS_SYSTEM_SETTING", p.read_text(encoding="utf-8"))]
    assert offenders == []
    # every reason is a literal allow-listed identifier (nothing request-derived can name one)
    assert all(re.fullmatch(r"[a-z_]+", r) for r in SYSTEM_REASONS)


def test_pg_helper_audits_every_system_scope(seeded, caplog):
    (client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role), seed = seeded
    from app.metrics import RLS_SYSTEM_SCOPES
    before = RLS_SYSTEM_SCOPES.labels("system_test")._value.get()
    with caplog.at_level("INFO", logger="ai_business_os.rls_system"):
        db = AppSession()
        with system_scope(db, "system_test"):
            pass
        db.close()
    assert RLS_SYSTEM_SCOPES.labels("system_test")._value.get() == before + 1
    assert any(getattr(r, "reason", None) == "system_test" for r in caplog.records)


def test_pg_kernel_global_kill_switch_visible_to_every_tenant_and_written_only_as_system(seeded):
    (client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role), seed = seeded
    a = ids["a"]
    app_stores = KernelStores(sessionmaker(bind=app_engine, expire_on_commit=False))
    assert app_stores.kill_switches.is_global() is True                      # owner set it above; unscoped read works
    app_stores.kill_switches.set_global(False)                               # explicit system scope inside the store
    assert app_stores.kill_switches.is_global() is False
    app_stores.kill_switches.set_global(True)
    db = AppSession()
    set_rls_org(db, a)
    assert db.execute(text("SELECT active FROM kernel_kill_switches WHERE scope = 'global'")).scalar() is True
    db.close()
    db = AppSession()                                                        # a raw unscoped write is refused
    with pytest.raises(DBAPIError, match=RLS):
        db.execute(text("INSERT INTO kernel_kill_switches VALUES ('global', '', false, now()) "
                        "ON CONFLICT (scope, tenant_id) DO UPDATE SET active = false"))
    db.rollback(); db.close()
    owner_stores = KernelStores(sessionmaker(bind=owner_engine, expire_on_commit=False))
    assert owner_stores.kill_switches.is_global() is True


def test_pg_policies_are_strict_for_every_protected_table(role_env):
    owner_engine = role_env[6]
    with owner_engine.connect() as c:
        rows = {(r[0], r[1]): r for r in c.execute(text(
            "SELECT tablename, policyname, cmd, qual, with_check FROM pg_policies WHERE schemaname = current_schema()"))}
    for table in RLS_PROTECTED_TABLES:
        pol = rows[(table, "tenant_isolation")]
        for expr in (pol[3], pol[4]):
            if expr is None:
                assert table == "kernel_kill_switches" and pol[2] == "SELECT"
                continue
            assert "rls_system" in expr and "current_org_id" in expr, (table, expr)
            assert " IS NULL" not in expr, (table, expr)          # the loose "unset = unrestricted" branch is gone


# ---------------------------------------------------------------------------------------- SQLite (no RLS there)
def test_sqlite_helpers_are_harmless_and_validate_reasons():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    S = sessionmaker(bind=engine, expire_on_commit=False)
    with system_session("system_test", S) as db:
        assert db.execute(text("SELECT 1")).scalar() == 1
        assert db.info["rls_system"] == "system_test"
    db = S()
    with system_scope(db, "system_test"):
        assert db.execute(text("SELECT 1")).scalar() == 1
    assert "rls_system" not in db.info
    set_rls_user(db, 5)
    assert db.info["rls_user_id"] == "5"
    with pytest.raises(ValueError):
        mark_system(db, "nope")
    with pytest.raises(ValueError):
        set_rls_user(db, "1; drop table users")        # only integers can ever reach the setting
    db.close()
