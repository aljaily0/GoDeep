"""AI Governance on PostgreSQL (migration 0047): up/down/up with archive, FORCE RLS + tenant isolation on the three tables
for the NOSUPERUSER NOBYPASSRLS runtime role, append-only egress audit. Skipped unless TEST_DATABASE_URL is a disposable
PostgreSQL (run through the locked runner). Test names contain 'postgres' so `-k postgres` selects them; the `scratch`
fixture skips them when no database is configured."""
import secrets

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.enterprise_core import RLS_PROTECTED_TABLES, rls_policy_problems
from tests.test_task_journey_migration import alembic, q, scoped, scratch, seed_org_user, tables  # noqa: F401

PREV = "0046_engineering_execution"
NEW_TABLES = ("ai_model_approvals", "ai_egress_policies", "ai_egress_audit")

INS_APPROVAL = ("INSERT INTO ai_model_approvals (organization_id, provider_id, model_id, status, decided_at, note) "
                "VALUES (:o, 'local', :m, 'approved', now(), '')")
INS_POLICY = ("INSERT INTO ai_egress_policies (organization_id, enabled, allowed_categories, max_query_chars, "
              "allowed_providers, allowed_url_hosts, private_terms, retrieval_enabled, retrieval_sources, version, updated_at) "
              "VALUES (:o, false, '[]', 200, '[]', '[]', '[]', false, '[]', 1, now())")
INS_AUDIT = ("INSERT INTO ai_egress_audit (organization_id, kind, decision, reasons, detections, created_at) "
             "VALUES (:o, 'query', 'denied', '[\"egress_disabled\"]', '[]', now())")


def test_postgres_0047_up_down_up_archives_non_empty_tables(scratch):  # noqa: F811
    s = scratch
    alembic(s, "upgrade", "head")
    assert set(NEW_TABLES) <= tables(s)
    alembic(s, "downgrade", PREV)                                            # empty tables: dropped, no archive
    assert not set(NEW_TABLES) & tables(s)
    assert not {t for t in tables(s) if t.endswith("__0047_archive")}
    alembic(s, "upgrade", "head")
    (org,), _ = seed_org_user(s)
    q(s, INS_APPROVAL, o=org, m="m1")
    q(s, INS_POLICY, o=org)
    q(s, INS_AUDIT, o=org)
    alembic(s, "downgrade", PREV)                                            # owner role sees every row: copied then dropped
    assert not set(NEW_TABLES) & tables(s)
    assert {f"{t}__0047_archive" for t in NEW_TABLES} <= tables(s)
    assert q(s, "SELECT model_id FROM ai_model_approvals__0047_archive") == [("m1",)]
    alembic(s, "upgrade", "head")
    assert set(NEW_TABLES) <= tables(s)


@pytest.fixture
def app_db(scratch):  # noqa: F811
    s = scratch
    alembic(s, "upgrade", "head")
    role, pw = "aurora_g_" + secrets.token_hex(3), secrets.token_hex(12)
    s["roles"].append(role)
    q(s, f"CREATE ROLE {role} LOGIN PASSWORD '{pw}' NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION")
    q(s, f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}")
    q(s, f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}")
    (a, b), user = seed_org_user(s, 2)
    for org in (a, b):
        q(s, INS_APPROVAL, o=org, m=f"model-{org}")
        q(s, INS_POLICY, o=org)
        q(s, INS_AUDIT, o=org)
    eng = create_engine(make_url(s["url"]).set(username=role, password=pw))
    yield s, eng, a, b
    eng.dispose()


def test_postgres_runtime_role_has_no_bypassrls_and_rls_is_forced(app_db):
    s, eng, a, b = app_db
    with eng.connect() as c:
        assert c.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one() == (False, False)
        assert set(NEW_TABLES) <= set(RLS_PROTECTED_TABLES)
        assert rls_policy_problems(c) == []
    for t in NEW_TABLES:
        assert q(s, "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t", t=t) == [(True, True)]
        assert q(s, "SELECT count(*) FROM pg_policies WHERE tablename = :t AND policyname = 'tenant_isolation'", t=t)[0][0] == 1


def test_postgres_tenant_isolation_on_all_three_tables(app_db):
    s, eng, a, b = app_db
    with eng.begin() as c:                                                    # unscoped: nothing visible
        for t in NEW_TABLES:
            assert c.execute(text(f"SELECT count(*) FROM {t}")).scalar() == 0
    for org, other in ((a, b), (b, a)):
        with eng.begin() as c:
            scoped(c, org)
            assert [r[0] for r in c.execute(text("SELECT model_id FROM ai_model_approvals"))] == [f"model-{org}"]
            assert [r[0] for r in c.execute(text("SELECT organization_id FROM ai_egress_policies"))] == [org]
            assert [r[0] for r in c.execute(text("SELECT organization_id FROM ai_egress_audit"))] == [org]
        for sql in (INS_APPROVAL, INS_POLICY, INS_AUDIT):                     # cannot write into another tenant
            with eng.begin() as c:
                scoped(c, org)
                with pytest.raises(DBAPIError, match="row-level security"):
                    c.execute(text(sql), {"o": other, "m": "evil"})
    with eng.begin() as c:                                                    # unique (org, provider, model)
        scoped(c, a)
        with pytest.raises(IntegrityError):
            c.execute(text(INS_APPROVAL), {"o": a, "m": f"model-{a}"})
    with eng.begin() as c:                                                    # status check constraint
        scoped(c, a)
        with pytest.raises(IntegrityError):
            c.execute(text("UPDATE ai_model_approvals SET status = 'bogus'"))


def test_postgres_egress_audit_is_append_only_for_every_role(app_db):
    s, eng, a, b = app_db
    with pytest.raises(DBAPIError, match="append-only"):                      # owner too
        q(s, "UPDATE ai_egress_audit SET decision = 'allowed'")
    with pytest.raises(DBAPIError, match="append-only"):
        q(s, "DELETE FROM ai_egress_audit")
    with eng.begin() as c:
        scoped(c, a)
        with pytest.raises(DBAPIError, match="append-only"):
            c.execute(text("UPDATE ai_egress_audit SET decision = 'allowed'"))
    with eng.begin() as c:
        scoped(c, a)
        with pytest.raises(DBAPIError, match="append-only"):
            c.execute(text("DELETE FROM ai_egress_audit"))
