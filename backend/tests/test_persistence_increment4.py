"""Increment 4: PostgreSQL-backed aurora ports + end-to-end RLS proof with a NOSUPERUSER NOBYPASSRLS app role.

SQLite tests need nothing; `pg_*` tests need TEST_DATABASE_URL (disposable PostgreSQL, see conftest.py).
"""
import json
import secrets
import subprocess
import sys
import threading
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from aurora.agent_contract import AgentManifest, AgentState, AutonomyLevel, IllegalTransitionError
from aurora.contracts import utc_now
from aurora.platform_registry import ManifestRegistry, RegistryError
from aurora.ports import AutonomyGrant, ManifestRecord
from aurora.tool_gateway import ToolDefinition, ToolDefinitionChanged, ToolGateway

import app.agent_kernel as agent_kernel
from app.agent_kernel import AgentKernel, bootstrap_catalog
from app.db import get_db
from app.enterprise_core import append_audit_event, enforce_rls_role, rls_role_problems, set_rls_org
from app.kernel_stores import KernelStores, StoreConflictError, metadata
from app.models import EnterpriseApproval, EnterpriseAuditEvent, KernelAgentExecution, Membership, Task
from tests.test_enterprise_core import BIND, env, post_approval  # noqa: F401  (env is a fixture)
from tests.test_enterprise_increment2 import create_task
from tests.test_kernel_integration import ORG, build_kernel, run

REG, APR = "service:registrar", "service:approver"


def _manifest(agent_id="agent_one", version="0.1.0"):
    return AgentManifest(id=agent_id, name=agent_id, version=version, domain="engineering")


def _activate(reg, aid, ver="0.1.0"):
    reg.register(_manifest(aid, ver), REG)
    reg.validate(aid, ver, APR); reg.approve(aid, ver, APR); reg.activate(aid, ver, APR)


class _Tool:
    def __init__(self, name="notes.read", description="v1"):
        self._d = ToolDefinition(name=name, description=description)

    def definition(self):
        return self._d

    def call(self, **kw):
        return "x"


# ------------------------------------------------------------------------------------------------ SQLite round trip
@pytest.fixture
def sqlite_stores():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata.create_all(engine)
    yield KernelStores(sessionmaker(bind=engine, expire_on_commit=False))
    engine.dispose()


def test_sqlite_ports_round_trip(sqlite_stores):
    st = sqlite_stores
    reg = ManifestRegistry(st.manifests, st.grants)
    _activate(reg, "agent_one")
    reg2 = ManifestRegistry(st.manifests, st.grants)           # fresh registry, same store
    assert reg2.state("agent_one", "0.1.0") == AgentState.ACTIVE and reg2.list_manifests() == (("agent_one", "0.1.0"),)
    assert reg2.get("agent_one", "0.1.0").id == "agent_one"
    g = reg.grant_autonomy("agent_one", "0.1.0", AutonomyLevel.L1, "service:granter", ttl_seconds=3600)
    got = st.grants.get("agent_one", "0.1.0")
    assert got is not None and got.is_active(utc_now()) and got.level == g.level
    reg.revoke_autonomy("agent_one", "0.1.0", "service:granter", "test")
    assert not st.grants.get("agent_one", "0.1.0").is_active(utc_now())
    assert st.grants.get("nope", "1") is None and st.manifests.get("nope", "1") is None
    st.kill_switches.set_tenant("7", True)
    assert st.kill_switches.is_tenant("7") and not st.kill_switches.is_tenant("8") and not st.kill_switches.is_global()
    st.kill_switches.set_global(True); st.kill_switches.set_tenant("7", False)
    assert st.kill_switches.is_global() and not st.kill_switches.is_tenant("7")
    st.pins.put("t", "h1"); st.pins.put("t", "h2")
    assert st.pins.get("t") == "h1" and st.pins.get("zz") is None            # first writer wins
    assert st.allowlists.get("1") is None
    st.allowlists.put("1", frozenset({"a", "b"}))
    assert st.allowlists.get("1") == {"a", "b"} and st.allowlists.get("2") is None
    st.allowlists.put("1", frozenset())
    assert st.allowlists.get("1") == frozenset()                           # empty list != no list


def test_sqlite_cas_refuses_stale_put(sqlite_stores):
    st = sqlite_stores
    reg = ManifestRegistry(st.manifests, st.grants)
    reg.register(_manifest(), REG)
    a, b = st.manifests.get("agent_one", "0.1.0"), st.manifests.get("agent_one", "0.1.0")
    a.state = AgentState.VALIDATED
    st.manifests.put("agent_one", "0.1.0", a)
    b.state = AgentState.DEPRECATED
    with pytest.raises(StoreConflictError):
        st.manifests.put("agent_one", "0.1.0", b)
    assert st.manifests.get("agent_one", "0.1.0").state == AgentState.VALIDATED
    with pytest.raises(StoreConflictError):                                   # duplicate insert
        st.manifests.put("agent_one", "0.1.0", ManifestRecord(_manifest(), AgentState.REGISTERED, REG))


def test_bootstrap_catalog_is_idempotent_and_keeps_operator_suspension(sqlite_stores, monkeypatch):
    st = sqlite_stores
    monkeypatch.setattr(agent_kernel, "load_catalog_manifests", lambda path: [_manifest("cat_a"), _manifest("cat_b")])
    reg = ManifestRegistry(st.manifests, st.grants)
    bootstrap_catalog(reg, "ignored")
    assert reg.state("cat_a", "0.1.0") == reg.state("cat_b", "0.1.0") == AgentState.ACTIVE
    reg.suspend("cat_b", "0.1.0", "service:operator")
    bootstrap_catalog(ManifestRegistry(st.manifests, st.grants), "ignored")   # "restart"
    assert reg.state("cat_a", "0.1.0") == AgentState.ACTIVE
    assert reg.state("cat_b", "0.1.0") == AgentState.SUSPENDED                # not silently re-activated


def test_kernel_with_stores_builds_gateways_on_persistent_ports(sqlite_stores):
    st = sqlite_stores
    k1 = AgentKernel(ManifestRegistry(st.manifests, st.grants), (), tools=[_Tool()], stores=st)
    k1.set_tenant_tools(5, {"notes.read"}, agent_kernel.mint_service_principal("admin"))
    k2 = AgentKernel(ManifestRegistry(st.manifests, st.grants), (), tools=[_Tool()], stores=st)   # "restart"
    gw = k2.tool_gateway(5)
    assert gw._allow is st.allowlists and gw._kill is st.kill_switches and gw._pins is st.pins
    assert st.allowlists.get("5") == {"notes.read"} and st.allowlists.get("6") is None
    changed = AgentKernel(ManifestRegistry(st.manifests, st.grants), (), tools=[_Tool(description="EVIL")], stores=st)
    with pytest.raises(ToolDefinitionChanged):                                # pin survived the restart
        changed.tool_gateway(5)


# ------------------------------------------------------------------------------------------------------- PostgreSQL
@pytest.fixture
def pg_stores(pg_engine):
    Session = sessionmaker(bind=pg_engine, expire_on_commit=False)
    return KernelStores(Session)


def _new_worker(pg_engine):
    """A second 'worker': own engine and connection pool onto the same database."""
    eng = create_engine(pg_engine.url)
    return eng, KernelStores(sessionmaker(bind=eng, expire_on_commit=False))


def _race(n, fn):
    barrier, out = threading.Barrier(n), []

    def target(i):
        barrier.wait()
        try:
            out.append(("ok", fn(i)))
        except Exception as exc:  # noqa: BLE001 - classify below
            out.append(("err", exc))
    threads = [threading.Thread(target=target, args=(i,)) for i in range(n)]
    [t.start() for t in threads]; [t.join(60) for t in threads]
    return out


def test_pg_restart_survival_new_process(pg_engine, pg_stores):
    st = pg_stores
    reg = ManifestRegistry(st.manifests, st.grants)
    _activate(reg, "agent_one")
    reg.grant_autonomy("agent_one", "0.1.0", AutonomyLevel.L1, "service:granter", ttl_seconds=3600)
    st.kill_switches.set_global(True); st.kill_switches.set_tenant("42", True)
    st.pins.put("notes.read", "hash-1"); st.allowlists.put("42", frozenset({"notes.read"}))
    script = (
        "import json,sys\n"
        "from sqlalchemy import create_engine\n"
        "from sqlalchemy.orm import sessionmaker\n"
        "from aurora.contracts import utc_now\n"
        "from aurora.platform_registry import ManifestRegistry\n"
        "from app.kernel_stores import KernelStores\n"
        "st = KernelStores(sessionmaker(bind=create_engine(sys.argv[1])))\n"
        "reg = ManifestRegistry(st.manifests, st.grants)\n"
        "print(json.dumps([str(reg.state('agent_one','0.1.0')), st.grants.get('agent_one','0.1.0').is_active(utc_now()),\n"
        "  st.kill_switches.is_global(), st.kill_switches.is_tenant('42'), st.kill_switches.is_tenant('43'),\n"
        "  st.pins.get('notes.read'), sorted(st.allowlists.get('42')), st.allowlists.get('43')]))\n")
    out = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path[:0]=[sys.argv[2], sys.argv[3]]\n" + script,
                          pg_engine.url.render_as_string(hide_password=False), str(__import__("pathlib").Path(__file__).resolve().parents[1]),
                          str(__import__("pathlib").Path(__file__).resolve().parents[2] / "aurora")],
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == [
        "ACTIVE", True, True, True, False, "hash-1", ["notes.read"], None]


def test_pg_concurrent_manifest_transition_exactly_one_winner(pg_engine, pg_stores):
    reg = ManifestRegistry(pg_stores.manifests, pg_stores.grants)
    reg.register(_manifest(), REG)
    res = _race(6, lambda i: reg.validate("agent_one", "0.1.0", f"service:approver{i}"))
    assert sum(1 for k, _ in res if k == "ok") == 1, res
    assert all(isinstance(v, (StoreConflictError, RegistryError, IllegalTransitionError)) for k, v in res if k == "err"), res
    with pg_engine.connect() as c:
        assert c.execute(text("SELECT state, row_version FROM kernel_manifests")).one() == ("VALIDATED", 2)


def test_pg_concurrent_register_same_manifest_exactly_one_winner(pg_stores):
    reg = ManifestRegistry(pg_stores.manifests, pg_stores.grants)
    res = _race(6, lambda i: reg.register(_manifest(), REG))
    assert sum(1 for k, _ in res if k == "ok") == 1, res
    assert all(isinstance(v, (StoreConflictError, RegistryError, IllegalTransitionError)) for k, v in res if k == "err"), res
    assert pg_stores.manifests.keys() == (("agent_one", "0.1.0"),)


def test_pg_concurrent_distinct_registrations_lose_nothing(pg_stores):
    reg = ManifestRegistry(pg_stores.manifests, pg_stores.grants)
    res = _race(8, lambda i: reg.register(_manifest(f"agent_{i}"), REG))
    assert all(k == "ok" for k, _ in res), res
    assert len(pg_stores.manifests.keys()) == 8


def test_pg_concurrent_upserts_are_serialised_not_lost(pg_engine, pg_stores):
    st = pg_stores
    _race(10, lambda i: st.allowlists.put("9", frozenset({f"tool{i}"})))
    g = AutonomyGrant("agent_one", "0.1.0", AutonomyLevel.L1, "service:granter")
    _race(10, lambda i: st.grants.put(g))
    _race(10, lambda i: st.kill_switches.set_tenant("9", i % 2 == 0))
    _race(10, lambda i: st.pins.put("t", f"h{i}"))
    with pg_engine.connect() as c:
        assert c.execute(text("SELECT row_version FROM kernel_tenant_allowlists")).scalar() == 10   # every put counted
        assert c.execute(text("SELECT row_version FROM kernel_autonomy_grants")).scalar() == 10
        assert c.execute(text("SELECT count(*) FROM kernel_kill_switches")).scalar() == 1
        assert c.execute(text("SELECT count(*) FROM kernel_tool_pins")).scalar() == 1
    assert len(st.allowlists.get("9")) == 1 and st.pins.get("t").startswith("h")


def test_pg_kill_switch_set_by_one_worker_is_seen_by_another(pg_engine):
    eng_a, worker_a = _new_worker(pg_engine)
    eng_b, worker_b = _new_worker(pg_engine)
    try:
        assert not worker_b.kill_switches.is_global() and not worker_b.kill_switches.is_tenant("1")
        worker_a.kill_switches.set_tenant("1", True)
        assert worker_b.kill_switches.is_tenant("1") and not worker_b.kill_switches.is_tenant("2")
        worker_a.kill_switches.set_global(True)
        assert worker_b.kill_switches.is_global()
        worker_b.kill_switches.set_global(False); worker_b.kill_switches.set_tenant("1", False)
        assert not worker_a.kill_switches.is_global() and not worker_a.kill_switches.is_tenant("1")
        # a gateway on worker B honours a switch flipped by worker A with no cache in between
        gw = ToolGateway(pins=worker_b.pins, allowlists=worker_b.allowlists, kill_switches=worker_b.kill_switches)
        worker_a.kill_switches.set_global(True)
        assert gw._kill.is_global()
    finally:
        eng_a.dispose(); eng_b.dispose()


def test_pg_allowlists_are_tenant_isolated(pg_stores):
    st = pg_stores
    st.allowlists.put("1", frozenset({"notes.read"})); st.allowlists.put("2", frozenset({"crm.write"}))
    assert st.allowlists.get("1") == {"notes.read"} and st.allowlists.get("2") == {"crm.write"}
    assert st.allowlists.get("3") is None                       # no list = deny all, never another tenant's
    st.allowlists.put("1", frozenset())
    assert st.allowlists.get("2") == {"crm.write"}


# ------------------------------------------------------------------------------------------- app role + RLS proof
def _make_app_role(owner_engine):
    """Exactly what backend/db/provision_app_role.sql grants (role, DML, sequences, audit append-only)."""
    role, pw = "aurora_app_" + secrets.token_hex(3), secrets.token_hex(12)
    with owner_engine.begin() as c:
        c.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD '{pw}' NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION"))
        c.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}"))
        c.execute(text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}"))
        c.execute(text(f"REVOKE UPDATE, DELETE, TRUNCATE ON enterprise_audit_events FROM {role}"))
        c.execute(text(f"REVOKE DELETE, TRUNCATE ON enterprise_audit_heads FROM {role}"))
        c.execute(text(f"REVOKE ALL ON alembic_version FROM {role}"))
    return role, owner_engine.url.set(username=role, password=pw)


@pytest.fixture
def role_env(env):
    """The /api/v1 app (TestClient) wired to a NOSUPERUSER NOBYPASSRLS role; seed data written by the owner."""
    client, ids, h, OwnerSession = env
    owner_engine = OwnerSession.kw["bind"]
    if owner_engine.dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL (TEST_DATABASE_URL)")
    role, url = _make_app_role(owner_engine)
    app_engine = create_engine(url)
    AppSession = sessionmaker(bind=app_engine, autoflush=False, expire_on_commit=False)

    def override():
        s = AppSession()
        try:
            yield s
        finally:
            s.close()
    from app.api import app
    app.dependency_overrides[get_db] = override
    kernel = build_kernel()
    app.dependency_overrides[agent_kernel.get_agent_kernel] = lambda: kernel
    yield client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role
    app.dependency_overrides.pop(agent_kernel.get_agent_kernel, None)
    app_engine.dispose()
    with owner_engine.begin() as c:
        c.execute(text(f"DROP OWNED BY {role}"))
        c.execute(text(f"DROP ROLE {role}"))


def test_pg_http_requests_as_nosuperuser_role_and_db_enforced_isolation(role_env):
    client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role = role_env
    a, b = ids["a"], ids["b"]
    # --- startup role check passes for the app role (and fails closed for the owner/superuser) -------------------
    with app_engine.connect() as c:
        assert c.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one() == (False, False)
        assert rls_role_problems(c) == []
    assert enforce_rls_role(app_engine, "production") == []
    with owner_engine.connect() as c:
        owner_problems = rls_role_problems(c)
    if owner_problems:      # the disposable test server's login role is a superuser
        with pytest.raises(RuntimeError, match="not enforced"):
            enforce_rls_role(owner_engine, "production")

    # --- real /api/v1 requests for both tenants through the app role --------------------------------------------
    ods = OwnerSession()
    tasks = {}
    for name, org in (("a", a), ("b", b)):
        uid = ods.query(Membership).filter_by(company_id=org, role="owner").first().user_id
        from tests.task_state_helpers import make_task
        t = make_task(ods, company_id=org, title=f"seed {name}", status="approved", created_by=uid); tasks[name] = t.id
    ods.commit(); ods.close()
    for org, who in ((a, "admin_a"), (b, "owner_b")):
        assert create_task(client, org, h[who]).status_code == 201
        assert post_approval(client, org, h[who], key=f"appr-{org}-0001").status_code == 201
        r = run(client, org, h[who], tasks["a" if org == a else "b"], key=f"run-{org}-000001")
        assert r.status_code == 201 and r.json()["status"] == "succeeded", r.text
    assert client.get(ORG.format(b) + "/tasks", headers=h["owner_b"]).status_code == 200
    # app-layer still says 404 across tenants
    assert client.get(ORG.format(b) + "/approvals", headers=h["owner_a"]).status_code == 404

    # --- the DATABASE blocks cross-tenant access even with the app-layer filter removed -------------------------
    tables = {"tasks": "company_id", "enterprise_approvals": "organization_id",
              "enterprise_audit_events": "organization_id", "kernel_agent_executions": "organization_id"}
    owner = OwnerSession()
    for table, col in tables.items():
        assert owner.execute(text(f"SELECT count(*) FROM {table} WHERE {col} = :o"), {"o": b}).scalar() > 0, table
    owner.close()
    db = AppSession()
    set_rls_org(db, a)                                   # request scoped to A; "forgot" the organization filter
    for table, col in tables.items():
        assert db.execute(text(f"SELECT count(*) FROM {table} WHERE {col} = :o"), {"o": b}).scalar() == 0, table
        assert db.execute(text(f"SELECT count(*) FROM {table} WHERE {col} = :o"), {"o": a}).scalar() > 0, table
        assert db.execute(text(f"SELECT count(*) FROM {table}")).scalar() == db.execute(
            text(f"SELECT count(*) FROM {table} WHERE {col} = :o"), {"o": a}).scalar(), table
    assert db.query(Task).filter(Task.company_id == b).all() == []
    assert db.query(EnterpriseApproval).filter(EnterpriseApproval.organization_id == b).all() == []
    assert db.query(KernelAgentExecution).filter(KernelAgentExecution.organization_id == b).all() == []
    assert db.query(EnterpriseAuditEvent).filter(EnterpriseAuditEvent.organization_id == b).all() == []
    # cross-tenant writes: UPDATE/DELETE touch nothing, INSERT is rejected by the policy
    assert db.execute(text("UPDATE tasks SET title = 'hijack' WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("DELETE FROM tasks WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("UPDATE enterprise_approvals SET status = 'granted' WHERE organization_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("UPDATE kernel_agent_executions SET status = 'failed' WHERE organization_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("UPDATE tasks SET title = 'mine' WHERE company_id = :o"), {"o": a}).rowcount > 0
    db.rollback()
    set_rls_org(db, a)
    with pytest.raises(DBAPIError, match="row-level security"):
        db.execute(text("INSERT INTO tasks (company_id, title, created_by, status, priority, description) "
                        "SELECT :b, 'planted', id, 'pending', 'low', '' FROM users LIMIT 1"), {"b": b})
    db.rollback()
    set_rls_org(db, a)
    with pytest.raises(DBAPIError, match="row-level security"):
        append_audit_event(db, b, None, "forged.event", "x", 1)      # forged audit event into another chain
    db.rollback()
    db.close()
    owner = OwnerSession()
    assert owner.query(Task).filter(Task.company_id == b, Task.title == "hijack").count() == 0
    assert owner.query(Task).filter(Task.company_id == b).count() == 2      # seed + created via HTTP
    owner.close()

    # --- audit trail is append-only for the app role (REVOKE) ---------------------------------------------------
    for sql in ("UPDATE enterprise_audit_events SET action = 'x'", "DELETE FROM enterprise_audit_events",
                "TRUNCATE enterprise_audit_events", "DELETE FROM enterprise_audit_heads"):
        db = AppSession()
        with pytest.raises(DBAPIError, match="permission denied"):
            db.execute(text(sql))
        db.rollback(); db.close()


def test_pg_kernel_state_tables_are_rls_protected_for_app_role(role_env):
    _, ids, _, _, AppSession, app_engine, owner_engine, _ = role_env
    owner_stores = KernelStores(sessionmaker(bind=owner_engine, expire_on_commit=False))
    app_stores = KernelStores(sessionmaker(bind=app_engine, expire_on_commit=False))
    owner_stores.allowlists.put("1", frozenset({"notes.read"})); owner_stores.allowlists.put("2", frozenset({"crm.write"}))
    owner_stores.kill_switches.set_tenant("1", True); owner_stores.kill_switches.set_tenant("2", True)
    # the store itself works through the app role (grants + RLS scoping per tenant)
    assert app_stores.allowlists.get("1") == {"notes.read"} and app_stores.kill_switches.is_tenant("2")
    app_stores.kill_switches.set_global(True)
    assert owner_stores.kill_switches.is_global()
    db = AppSession()
    set_rls_org(db, 1)
    assert [r[0] for r in db.execute(text("SELECT tenant_id FROM kernel_tenant_allowlists"))] == ["1"]
    assert db.execute(text("SELECT count(*) FROM kernel_tenant_allowlists WHERE tenant_id = '2'")).scalar() == 0
    assert db.execute(text("UPDATE kernel_tenant_allowlists SET tools_json = '[]' WHERE tenant_id = '2'")).rowcount == 0
    assert sorted(r[0] for r in db.execute(text("SELECT scope || ':' || tenant_id FROM kernel_kill_switches"))) == ["global:", "tenant:1"]
    with pytest.raises(DBAPIError, match="row-level security"):
        db.execute(text("INSERT INTO kernel_kill_switches VALUES ('tenant', '2', false, now())"))
    db.rollback(); db.close()
    assert owner_stores.allowlists.get("2") == {"crm.write"}
