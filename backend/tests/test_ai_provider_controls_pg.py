"""AI provider controls + public-query confirmations on PostgreSQL (migration 0048): up/down/up with archive, FORCE RLS + tenant
isolation on the two tenant tables for the NOSUPERUSER NOBYPASSRLS runtime role, platform tables without RLS, append-only
platform events. Skipped unless TEST_DATABASE_URL is a disposable PostgreSQL (run through the locked runner). Test names
contain 'postgres' so `-k postgres` selects them."""
import secrets

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.enterprise_core import RLS_PROTECTED_TABLES, rls_policy_problems
from tests.test_task_journey_migration import alembic, q, scoped, scratch, seed_org_user, tables  # noqa: F401

PREV = "0047_ai_governance"
ALL_TABLES = ("ai_provider_tenant_controls", "ai_provider_global_controls", "ai_platform_provider_events",
              "ai_public_query_confirmations")
TENANT_TABLES = ("ai_provider_tenant_controls", "ai_public_query_confirmations")

INS_CONTROL = ("INSERT INTO ai_provider_tenant_controls (organization_id, provider_id, disabled, reason, updated_at) "
               "VALUES (:o, :p, true, 'r', now())")
INS_CONF = ("INSERT INTO ai_public_query_confirmations (id, organization_id, user_id, query_sha256, normalized_query, category, "
            "provider_id, model_id, created_at, expires_at) VALUES (:id, :o, :u, repeat('a', 64), 'q', 'official_docs', "
            "'gemini', 'm', now(), now() + interval '2 minutes')")
INS_GLOBAL = "INSERT INTO ai_provider_global_controls (provider_id, disabled, reason, updated_at) VALUES ('gemini', true, 'r', now())"
INS_EVENT = ("INSERT INTO ai_platform_provider_events (provider_id, scope, outcome, actor_role, previous_state, new_state, reason, "
             "created_at) VALUES ('gemini', 'platform', 'applied', 'platform_operator', 'enabled', 'disabled', 'r', now())")


def test_postgres_0048_up_down_up_archives_non_empty_tables(scratch):  # noqa: F811
    s = scratch
    alembic(s, "upgrade", "head")
    assert set(ALL_TABLES) <= tables(s)
    alembic(s, "downgrade", PREV)                                            # empty tables: dropped, no archive
    assert not set(ALL_TABLES) & tables(s)
    assert not {t for t in tables(s) if t.endswith("__0048_archive")}
    alembic(s, "upgrade", "head")
    (org,), user = seed_org_user(s)
    q(s, INS_CONTROL, o=org, p="gemini")
    q(s, INS_GLOBAL)
    q(s, INS_EVENT)
    q(s, INS_CONF, id="00000000-0000-4000-8000-000000000001", o=org, u=user)
    alembic(s, "downgrade", PREV)                                            # owner role sees every row: copied then dropped
    assert not set(ALL_TABLES) & tables(s)
    assert {f"{t}__0048_archive" for t in ALL_TABLES} <= tables(s)
    assert q(s, "SELECT provider_id FROM ai_provider_tenant_controls__0048_archive") == [("gemini",)]
    assert q(s, "SELECT provider_id FROM ai_provider_global_controls__0048_archive") == [("gemini",)]
    alembic(s, "upgrade", "head")
    assert set(ALL_TABLES) <= tables(s)


@pytest.fixture
def app_db(scratch):  # noqa: F811
    s = scratch
    alembic(s, "upgrade", "head")
    role, pw = "aurora_c_" + secrets.token_hex(3), secrets.token_hex(12)
    s["roles"].append(role)
    q(s, f"CREATE ROLE {role} LOGIN PASSWORD '{pw}' NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION")
    q(s, f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}")
    q(s, f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}")
    (a, b), user = seed_org_user(s, 2)
    for i, org in enumerate((a, b)):
        q(s, INS_CONTROL, o=org, p=f"prov-{org}")
        q(s, INS_CONF, id=f"00000000-0000-4000-8000-00000000000{i + 1}", o=org, u=user)
    q(s, INS_GLOBAL)
    q(s, INS_EVENT)
    eng = create_engine(make_url(s["url"]).set(username=role, password=pw))
    yield s, eng, a, b, user
    eng.dispose()


def test_postgres_runtime_role_has_no_bypassrls_and_rls_is_forced_on_the_tenant_tables(app_db):
    s, eng, a, b, user = app_db
    with eng.connect() as c:
        assert c.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one() == (False, False)
        assert set(TENANT_TABLES) <= set(RLS_PROTECTED_TABLES)
        assert rls_policy_problems(c) == []
    for t in TENANT_TABLES:
        assert q(s, "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t", t=t) == [(True, True)]
        assert q(s, "SELECT count(*) FROM pg_policies WHERE tablename = :t AND policyname = 'tenant_isolation'", t=t)[0][0] == 1
    for t in ("ai_provider_global_controls", "ai_platform_provider_events"):         # platform-wide: no tenant column, no RLS
        assert q(s, "SELECT relrowsecurity FROM pg_class WHERE relname = :t", t=t) == [(False,)]


def test_postgres_tenant_isolation_on_provider_controls_and_confirmations(app_db):
    s, eng, a, b, user = app_db
    with eng.begin() as c:                                                    # unscoped: nothing visible
        for t in TENANT_TABLES:
            assert c.execute(text(f"SELECT count(*) FROM {t}")).scalar() == 0
    for org, other in ((a, b), (b, a)):
        with eng.begin() as c:
            scoped(c, org)
            assert [r[0] for r in c.execute(text("SELECT provider_id FROM ai_provider_tenant_controls"))] == [f"prov-{org}"]
            assert [r[0] for r in c.execute(text("SELECT organization_id FROM ai_public_query_confirmations"))] == [org]
        with eng.begin() as c:                                                # cannot write into another tenant
            scoped(c, org)
            with pytest.raises(DBAPIError, match="row-level security"):
                c.execute(text(INS_CONTROL), {"o": other, "p": "evil"})
        with eng.begin() as c:
            scoped(c, org)
            with pytest.raises(DBAPIError, match="row-level security"):
                c.execute(text(INS_CONF), {"id": "00000000-0000-4000-8000-0000000000ff", "o": other, "u": user})
        with eng.begin() as c:                                                # cannot touch another tenant's rows
            scoped(c, org)
            c.execute(text("UPDATE ai_provider_tenant_controls SET disabled = false WHERE organization_id = :o"), {"o": other})
        assert q(s, "SELECT disabled FROM ai_provider_tenant_controls WHERE organization_id = :o", o=other) == [(True,)]
    with eng.begin() as c:                                                    # PK (organization_id, provider_id)
        scoped(c, a)
        with pytest.raises(IntegrityError):
            c.execute(text(INS_CONTROL), {"o": a, "p": f"prov-{a}"})


def test_postgres_platform_events_are_append_only_and_the_global_table_is_platform_wide(app_db):
    s, eng, a, b, user = app_db
    with pytest.raises(DBAPIError, match="append-only"):                      # owner too
        q(s, "UPDATE ai_platform_provider_events SET outcome = 'denied'")
    with pytest.raises(DBAPIError, match="append-only"):
        q(s, "DELETE FROM ai_platform_provider_events")
    with eng.begin() as c:
        scoped(c, a)
        assert c.execute(text("SELECT count(*) FROM ai_provider_global_controls")).scalar() == 1     # readable from any tenant scope
        with pytest.raises(DBAPIError, match="append-only"):
            c.execute(text("DELETE FROM ai_platform_provider_events"))
    with eng.begin() as c:
        scoped(c, a)
        with pytest.raises(IntegrityError):                                   # outcome check constraint
            c.execute(text(INS_EVENT.replace("'applied'", "'bogus'")))
