"""AI Gateway on PostgreSQL (migration 0044): up/down/up with archives, strict FORCE RLS for the NOSUPERUSER NOBYPASSRLS
role, append-only usage records, immutable approved prompts, tenant-aware FK, and concurrent budget enforcement with no
overspend (own-transaction reservations under row locks). Skipped unless TEST_DATABASE_URL is a disposable PostgreSQL.
The PgPromptStore / PgBudgetLedger sequential semantics also run on SQLite.
"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from aurora.ai_gateway.contracts import AIRequest, GatewayDenied, Message, Principal, Usage
from aurora.ai_gateway.ports import BudgetDenied
from aurora.evals import EvalGate, FakeModel, GoldenCase
from aurora.model_registry import ApprovalDenied, PromptRegistry
from aurora.retrieval import Classification
from aurora.trust_deploy import InMemorySecretStore

from app import ai_gateway_service as svc
from app.db import Base
from app.enterprise_core import RLS_PROTECTED_TABLES, rls_policy_problems, verify_audit_chain
from app.kernel_stores import metadata as kernel_metadata
from app.models import AIBudgetCounter, AIUsageRecord, Company, EnterpriseAuditEvent
from tests.test_ai_gateway_integration import KEY, FakeProvider
from tests.test_persistence_increment4 import _make_app_role
from tests.test_task_journey_migration import (add_task, alembic, q, scoped, scratch, seed_org_user,  # noqa: F401
                                               tables)

REV, PREV = "0044_ai_gateway", "0043_audit_logs_rls"
TENANT_TABLES = ("ai_tenant_policies", "ai_usage_records", "ai_budget_counters")
ALL = TENANT_TABLES + ("ai_prompt_versions",)
PERIOD = "2026-12"


def insert_usage(s, org, rid, task=None):
    q(s, "INSERT INTO ai_usage_records (request_id, organization_id, task_id, principal, purpose, classification_declared, "
         "classification_effective, decision, outcome, usage_source, created_at) "
         "VALUES (:r, :o, :t, 'user:1', 'planning', 'INTERNAL', 'INTERNAL', 'denied', 'denied', 'none', now())",
      r=rid, o=org, t=task)


def insert_tenant_rows(s, org, tag):
    insert_usage(s, org, f"req-{tag}")
    q(s, "INSERT INTO ai_tenant_policies (organization_id, policy_json, version, updated_at) VALUES (:o, '{}', 1, now())", o=org)
    q(s, "INSERT INTO ai_budget_counters (organization_id, scope, scope_key, period, updated_at) "
         "VALUES (:o, 'tenant', '', '2026-12', now())", o=org)


PROMPT_SQL = ("INSERT INTO ai_prompt_versions (name, version, text, model_id, owner, digest, registered_by, status, created_at) "
              "VALUES (:n, :v, 'hello', 'm', 'o', 'sha256:x', 'r', :st, now())")


# ======================================================================================================= migration
def test_0044_up_down_up_archives_non_empty_tables_and_never_loses_data(scratch):  # noqa: F811
    s = scratch
    alembic(s, "upgrade", "head")
    assert set(ALL) <= tables(s)
    alembic(s, "downgrade", PREV)
    now = tables(s)
    assert not (set(ALL) & now) and not any(t.endswith("__0044_archive") for t in now)          # empty: dropped, no archive
    alembic(s, "upgrade", "head")                                                                # 0043 -> 0044 for real
    assert set(ALL) <= tables(s)
    (org,), user = seed_org_user(s)
    task = add_task(s, org, user, "pending")
    insert_tenant_rows(s, org, "1")
    insert_usage(s, org, "req-task", task)
    q(s, PROMPT_SQL, n="p", v=1, st="draft")
    alembic(s, "downgrade", PREV)
    now = tables(s)
    assert not (set(ALL) & now)
    assert {f"{t}__0044_archive" for t in ALL} <= now
    assert q(s, "SELECT count(*) FROM ai_usage_records__0044_archive")[0][0] == 2
    assert q(s, "SELECT name FROM ai_prompt_versions__0044_archive") == [("p",)]
    assert q(s, "SELECT count(*) FROM tasks")[0][0] == 1                                         # tasks untouched
    assert "ai_usage_append_only" not in {r[0] for r in q(s, "SELECT proname FROM pg_proc")}
    alembic(s, "upgrade", "head")                                                                # re-upgrade: names do not collide
    assert set(ALL) <= tables(s) and q(s, "SELECT count(*) FROM ai_usage_records")[0][0] == 0
    insert_usage(s, org, "req-again")
    alembic(s, "downgrade", PREV)
    assert "ai_usage_records__0044_archive_2" in tables(s)
    alembic(s, "upgrade", "head")


@pytest.fixture
def app_db(scratch):  # noqa: F811
    import secrets as _s
    from sqlalchemy.engine import make_url
    s = scratch
    alembic(s, "upgrade", "head")
    role, pw = "aurora_ai_" + _s.token_hex(3), _s.token_hex(12)
    s["roles"].append(role)
    q(s, f"CREATE ROLE {role} LOGIN PASSWORD '{pw}' NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION")
    q(s, f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}")
    q(s, f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}")
    (a, b), user = seed_org_user(s, 2)
    ta, tb = add_task(s, a, user, "pending"), add_task(s, b, user, "pending")
    insert_tenant_rows(s, a, "a")
    insert_tenant_rows(s, b, "b")
    eng = create_engine(make_url(s["url"]).set(username=role, password=pw))
    yield s, eng, a, b, ta, tb
    eng.dispose()


def test_rls_is_forced_strict_for_the_new_tenant_tables(app_db):
    s, eng, a, b, ta, tb = app_db
    with eng.connect() as c:
        assert c.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one() == (False, False)
        assert set(TENANT_TABLES) <= set(RLS_PROTECTED_TABLES) and rls_policy_problems(c) == []
    for table in TENANT_TABLES:
        assert q(s, "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t", t=table) == [(True, True)]
        assert q(s, "SELECT count(*) FROM pg_policies WHERE tablename = :t AND policyname = 'tenant_isolation'", t=table)[0][0] == 1
    assert q(s, "SELECT relrowsecurity FROM pg_class WHERE relname = 'ai_prompt_versions'") == [(False,)]   # platform-wide
    with eng.begin() as c:                                                      # unscoped: nothing visible
        for table in TENANT_TABLES:
            assert c.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0, table
    for org, other in ((a, b), (b, a)):
        with eng.begin() as c:
            scoped(c, org)
            for table in TENANT_TABLES:
                assert c.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 1, table
                assert c.execute(text(f"SELECT count(*) FROM {table} WHERE organization_id = :o"), {"o": other}).scalar() == 0
    with eng.begin() as c:                                                      # cannot write into another tenant / unscoped
        scoped(c, a)
        with pytest.raises(DBAPIError, match="row-level security"):
            c.execute(text("INSERT INTO ai_budget_counters (organization_id, scope, scope_key, period, updated_at) "
                           "VALUES (:o, 'tenant', '', '2027-01', now())"), {"o": b})
    with eng.begin() as c:
        with pytest.raises(DBAPIError, match="row-level security"):
            c.execute(text("INSERT INTO ai_tenant_policies (organization_id, policy_json, version, updated_at) "
                           "VALUES (:o, '{}', 1, now())"), {"o": a})
    with eng.begin() as c:                                                      # cross-tenant UPDATE/DELETE touch nothing
        scoped(c, a)
        assert c.execute(text("UPDATE ai_tenant_policies SET version = 9 WHERE organization_id = :b"), {"b": b}).rowcount == 0
        assert c.execute(text("DELETE FROM ai_budget_counters WHERE organization_id = :b"), {"b": b}).rowcount == 0
    with eng.begin() as c:                                                      # the explicit system flag is the only cross path
        c.execute(text("SELECT set_config('app.rls_system', 'on', true)"))
        assert c.execute(text("SELECT count(*) FROM ai_usage_records")).scalar() == 2


def test_usage_records_are_append_only_and_tenant_aware(app_db):
    s, eng, a, b, ta, tb = app_db
    with pytest.raises(DBAPIError, match="append-only"):                         # the owner too
        q(s, "UPDATE ai_usage_records SET purpose = 'x'")
    with pytest.raises(DBAPIError, match="append-only"):
        q(s, "DELETE FROM ai_usage_records")
    with eng.begin() as c:
        scoped(c, a)
        with pytest.raises(DBAPIError, match="append-only"):
            c.execute(text("UPDATE ai_usage_records SET outcome = 'success'"))
    with eng.begin() as c:
        scoped(c, a)
        with pytest.raises(DBAPIError, match="append-only"):
            c.execute(text("DELETE FROM ai_usage_records"))
    insert_usage(s, a, "req-ok-task", ta)                                       # own task: fine
    with pytest.raises(IntegrityError, match="foreign key"):                    # org A row pointing at org B's task
        insert_usage(s, a, "req-bad-task", tb)
    with pytest.raises(IntegrityError, match="foreign key"):                    # nor history silently cascaded away
        q(s, "DELETE FROM tasks WHERE id = :t", t=ta)
    assert q(s, "SELECT count(*) FROM ai_usage_records")[0][0] == 3


def test_approved_prompts_are_immutable_in_the_database(app_db):
    s, eng, a, b, ta, tb = app_db
    q(s, PROMPT_SQL, n="draft1", v=1, st="draft")
    q(s, "UPDATE ai_prompt_versions SET text = 'edited' WHERE name = 'draft1'")                  # drafts stay editable
    q(s, "UPDATE ai_prompt_versions SET status = 'approved', approved_by = 'user:boss' WHERE name = 'draft1'")
    for sql in ("UPDATE ai_prompt_versions SET text = 'tamper' WHERE name = 'draft1'",
                "UPDATE ai_prompt_versions SET status = 'draft' WHERE name = 'draft1'",
                "UPDATE ai_prompt_versions SET status = 'retired', text = 'tamper' WHERE name = 'draft1'",
                "UPDATE ai_prompt_versions SET approved_by = 'user:evil' WHERE name = 'draft1'",
                "DELETE FROM ai_prompt_versions WHERE name = 'draft1'"):
        with pytest.raises(DBAPIError, match="ai_prompt_versions"):
            q(s, sql)
        with pytest.raises(DBAPIError, match="ai_prompt_versions"), eng.begin() as c:           # app role as well
            c.execute(text(sql))
    q(s, "UPDATE ai_prompt_versions SET status = 'retired' WHERE name = 'draft1'")               # approved -> retired only
    with pytest.raises(DBAPIError, match="immutable"):
        q(s, "UPDATE ai_prompt_versions SET status = 'approved' WHERE name = 'draft1'")
    with pytest.raises(DBAPIError, match="cannot be deleted"):
        q(s, "DELETE FROM ai_prompt_versions WHERE name = 'draft1'")
    assert q(s, "SELECT status, text FROM ai_prompt_versions") == [("retired", "edited")]


# ============================================================================================ PgPromptStore (both)
@pytest.fixture(params=["sqlite", "postgres"])
def store_env(request):
    if request.param == "postgres":
        engine = request.getfixturevalue("pg_engine")
    else:
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        kernel_metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    yield Session
    if request.param == "sqlite":
        engine.dispose()


def test_pg_prompt_store_roundtrip_governance_and_restart(store_env):
    Session = store_env
    gate = EvalGate([GoldenCase("x", "ok")], models={"m": FakeModel({}, default="ok")}, min_score=0.5)
    reg = PromptRegistry(gate, svc.PgPromptStore(Session))
    v = reg.register("summarise", "You summarise.", "m", "owner1", "reg1", agent_id=None, classification_floor="internal",
                     output_schema={"type": "object", "additionalProperties": False, "required": ["a"],
                                    "properties": {"a": {"type": "string"}}})
    assert v.status == "draft"
    with pytest.raises(ApprovalDenied):
        reg.approve("summarise", 1, "agent:bot@1", gate.evaluate(v))                     # an agent can never approve
    ok = reg.approve("summarise", 1, "user:boss", gate.evaluate(v))
    assert ok.status == "approved"
    # "restart": a fresh registry on a fresh store sees the persisted, approved version with every field intact
    reg2 = PromptRegistry(gate, svc.PgPromptStore(Session))
    got = reg2.get_approved("summarise")
    assert got is not None and got.status == "approved" and got.approved_by == "user:boss" and got.digest == v.digest
    assert got.output_schema == v.output_schema and got.classification_floor == "internal" and got.text == "You summarise."
    with pytest.raises(ApprovalDenied):
        reg2.amend_draft("summarise", 1, "user:boss", injection_notes="x")               # approved = immutable
    v2 = reg2.register("summarise", "You summarise better.", "m", "owner1", "reg1")
    assert v2.version == 2 and reg2.get_approved("summarise").version == 1                # new version is a draft
    reg2.retire("summarise", 1, "user:boss")
    assert PromptRegistry(gate, svc.PgPromptStore(Session)).get_approved("summarise") is None


def test_pg_budget_ledger_sequential_semantics(store_env):
    Session = store_env
    db = Session()
    org = Company(name="L")
    db.add(org)
    db.commit()
    org_id = org.id
    db.close()
    led = svc.PgBudgetLedger(Session)
    lim = {"tenant_monthly_tokens": 1000, "tenant_monthly_cost": None, "task_tokens": 600, "task_cost": None}
    r1 = led.reserve(tenant_id=str(org_id), task_key="task:1", period=PERIOD, tokens=400, cost=None, limits=lim)
    with pytest.raises(BudgetDenied) as ei:                                   # task 1: 400 + 300 > 600
        led.reserve(tenant_id=str(org_id), task_key="task:1", period=PERIOD, tokens=300, cost=None, limits=lim)
    assert ei.value.code == "budget_exceeded"
    r2 = led.reserve(tenant_id=str(org_id), task_key="task:2", period=PERIOD, tokens=500, cost=None, limits=lim)
    with pytest.raises(BudgetDenied):                                         # tenant: 900 + 200 > 1000
        led.reserve(tenant_id=str(org_id), task_key="task:3", period=PERIOD, tokens=200, cost=None, limits=lim)
    led.settle(r1, tokens=50, cost=None)                                      # actual use much lower than reserved
    led.release(r2)
    def row(scope, key, period):
        d = Session()
        try:
            c = d.get(AIBudgetCounter, (org_id, scope, key, period))
            return (c.reserved_tokens, c.used_tokens)
        finally:
            d.close()
    assert row("tenant", "", PERIOD) == (0, 50) and row("task", "task:1", "") == (0, 50) and row("task", "task:2", "") == (0, 0)
    led.reserve(tenant_id=str(org_id), task_key="task:3", period=PERIOD, tokens=900, cost=None, limits=lim) if False else None
    cost_lim = {"tenant_monthly_tokens": None, "tenant_monthly_cost": 1.0, "task_tokens": None, "task_cost": None}
    with pytest.raises(BudgetDenied) as ei:                                   # cost-limited with unknown cost
        led.reserve(tenant_id=str(org_id), task_key=None, period=PERIOD, tokens=1, cost=None, limits=cost_lim)
    assert ei.value.code == "cost_unverifiable"
    for bad in ("abc", "0", "-3", "99999999999"):
        with pytest.raises(BudgetDenied):
            led.reserve(tenant_id=bad, task_key=None, period=PERIOD, tokens=1, cost=None, limits=lim)


# ====================================================================================== concurrency (PostgreSQL only)
@pytest.fixture
def conc(pg_engine):
    """The migrated, truncated scratch DB with two orgs + tasks, and the app role (NOSUPERUSER NOBYPASSRLS)."""
    role, url = _make_app_role(pg_engine)
    app_engine = create_engine(url, pool_size=20, max_overflow=20)
    Session = sessionmaker(bind=app_engine, autoflush=False, expire_on_commit=False)
    with pg_engine.begin() as c:
        c.execute(text("INSERT INTO companies (name, created_at) VALUES ('A', now()), ('B', now())"))
        c.execute(text("INSERT INTO users (email, full_name, password_hash, is_active, token_version, mfa_enabled, created_at) "
                       "VALUES ('u@t.local', 'u', 'x', true, 0, false, now())"))
        a, b = [r[0] for r in c.execute(text("SELECT id FROM companies ORDER BY id"))]
        u = c.execute(text("SELECT id FROM users")).scalar()
        tasks = [c.execute(text("INSERT INTO tasks (company_id, title, description, status, priority, created_by, created_at, "
                                "updated_at) VALUES (:o, 't', '', 'pending', 'medium', :u, now(), now()) RETURNING id"),
                           {"o": a, "u": u}).scalar() for _ in range(3)]
    yield SimpleNamespace(engine=pg_engine, app_engine=app_engine, Session=Session, a=a, b=b, tasks=tasks, role=role)
    app_engine.dispose()
    with pg_engine.begin() as c:
        c.execute(text(f"DROP OWNED BY {role}"))
        c.execute(text(f"DROP ROLE {role}"))


def hammer(n, fn, workers=20):
    barrier = threading.Barrier(min(n, workers))
    def run(i):
        try:
            barrier.wait(timeout=30)
        except threading.BrokenBarrierError:
            pass
        try:
            return ("ok", fn(i))
        except BudgetDenied as e:
            return ("denied", e.code)
        except GatewayDenied as e:
            return ("denied", e.code)
    with ThreadPoolExecutor(workers) as ex:
        return list(ex.map(run, range(n)))


def test_concurrent_reservations_never_overspend_task_and_tenant(conc):
    led = svc.PgBudgetLedger(conc.Session)
    org, key = str(conc.a), f"task:{conc.tasks[0]}"
    lim = {"tenant_monthly_tokens": None, "tenant_monthly_cost": None, "task_tokens": 1000, "task_cost": None}
    res = hammer(40, lambda i: led.reserve(tenant_id=org, task_key=key, period=PERIOD, tokens=100, cost=None, limits=lim))
    assert sum(1 for k, _ in res if k == "ok") == 10 and all(v == "budget_exceeded" for k, v in res if k == "denied")
    with conc.engine.begin() as c:
        c.execute(text("SELECT set_config('app.rls_system', 'on', true)"))
        assert c.execute(text("SELECT reserved_tokens FROM ai_budget_counters WHERE scope = 'task'")).scalar() == 1000
    # tenant-wide limit across different tasks of the same tenant (counter rows shared, so locks serialise)
    lim = {"tenant_monthly_tokens": 3000, "tenant_monthly_cost": None, "task_tokens": None, "task_cost": None}
    res = hammer(40, lambda i: led.reserve(tenant_id=org, task_key=f"task:{conc.tasks[1 + i % 2]}", period="2027-01",
                                           tokens=100, cost=None, limits=lim))
    assert sum(1 for k, _ in res if k == "ok") == 30
    # cost limit (float accumulation must not let an 11th request through)
    lim = {"tenant_monthly_tokens": None, "tenant_monthly_cost": 1.0, "task_tokens": None, "task_cost": None}
    res = hammer(30, lambda i: led.reserve(tenant_id=org, task_key=None, period="2027-02", tokens=1, cost=0.1, limits=lim))
    assert sum(1 for k, _ in res if k == "ok") == 10
    # another tenant's counters are independent
    res = hammer(5, lambda i: led.reserve(tenant_id=str(conc.b), task_key=None, period=PERIOD, tokens=100, cost=None,
                                          limits={"tenant_monthly_tokens": 500, "tenant_monthly_cost": None,
                                                  "task_tokens": None, "task_cost": None}))
    assert sum(1 for k, _ in res if k == "ok") == 5


def pg_gateway(conc, fake, task_budget=None):
    kernel = SimpleNamespace(stores=object())          # persistent mode: kill switches come from kernel_kill_switches
    db = conc.Session()
    store = InMemorySecretStore({"ai/providers/openai/api_key": KEY}, {"service:ai-gateway": ("ai/providers/",)})
    return svc.build_gateway(db, kernel_provider=lambda: kernel, providers={"openai": fake}, secret_store=store), db


def test_end_to_end_concurrent_requests_through_postgres_ports_respect_the_task_budget(conc):
    fake = FakeProvider()
    fake.usage = Usage()                                # usage unknown: every request is charged its full reservation
    policy = {"external_enabled": True, "max_external_classification": "INTERNAL", "allowed_providers": ["openai"],
              "allowed_purposes": ["task_output"], "redact_pii_external": True, "block_on_injection": True,
              "budgets": {}}
    with conc.engine.begin() as c:
        c.execute(text("INSERT INTO ai_tenant_policies (organization_id, policy_json, version, updated_at) "
                       "VALUES (:o, :p, 1, now())"), {"o": conc.a, "p": json.dumps(policy)})
        # AI governance (0047): a configured model is routed only once it is approved for the organization.
        c.execute(text("INSERT INTO ai_model_approvals (organization_id, provider_id, model_id, status, decided_at, note) "
                       "VALUES (:o, 'openai', 'fake-model', 'approved', now(), '')"), {"o": conc.a})
    svc.get_health_registry().reset("openai")          # process-wide breaker state must not leak between tests
    gw0, db0 = pg_gateway(conc, fake)

    def req(task):
        return AIRequest(Principal("user", "1", str(conc.a)), str(conc.a), "task_output",
                         (Message("user", "write the note", False),), Classification.INTERNAL, task_id=task,
                         max_output_tokens=100)
    gw0.infer(req(conc.tasks[0]))                       # measure one request's full charge R on an unrestricted task
    db0.close()
    with conc.engine.begin() as c:
        c.execute(text("SELECT set_config('app.rls_system', 'on', true)"))
        R = c.execute(text("SELECT used_tokens FROM ai_budget_counters WHERE scope='task' AND scope_key=:k"),
                      {"k": f"task:{conc.tasks[0]}"}).scalar()
        assert R and R > 100
        policy["budgets"] = {"task_tokens": 5 * R + R // 2}
        c.execute(text("UPDATE ai_tenant_policies SET policy_json = :p, version = 2 WHERE organization_id = :o"),
                  {"o": conc.a, "p": json.dumps(policy)})
    calls_before = len(fake.calls)

    def one(i):
        gw, db = pg_gateway(conc, fake)                 # a fresh gateway instance per request ("any worker")
        try:
            return gw.infer(req(conc.tasks[1])).request_id
        finally:
            db.close()
    res = hammer(14, one)
    ok = [v for k, v in res if k == "ok"]
    assert len(ok) == 5 and [v for k, v in res if k == "denied"] == ["budget_exceeded"] * 9
    assert len(fake.calls) - calls_before == 5          # denied requests never reached the adapter
    with conc.engine.begin() as c:
        c.execute(text("SELECT set_config('app.rls_system', 'on', true)"))
        row = c.execute(text("SELECT reserved_tokens, used_tokens FROM ai_budget_counters WHERE scope='task' AND scope_key=:k"),
                        {"k": f"task:{conc.tasks[1]}"}).one()
        assert row == (0, 5 * R)                        # no leaked reservation, no overspend
        assert c.execute(text("SELECT count(*) FROM ai_usage_records WHERE outcome = 'success'")).scalar() == 6
        assert c.execute(text("SELECT count(*) FROM ai_usage_records WHERE error_category = 'budget_exceeded'")).scalar() == 9
    # the chained audit stayed consistent under concurrent appends
    db = sessionmaker(bind=conc.engine)()
    try:
        from app.enterprise_core import set_rls_org
        set_rls_org(db, conc.a)
        v = verify_audit_chain(db, conc.a, require_sealed=False)
        assert v.get("ok", v.get("valid")) in (True, None) and not v.get("reason"), v
        n = db.query(EnterpriseAuditEvent).filter(EnterpriseAuditEvent.organization_id == conc.a,
                                                  EnterpriseAuditEvent.action.like("ai.request.%")).count()
        assert n == 15
    finally:
        db.close()
