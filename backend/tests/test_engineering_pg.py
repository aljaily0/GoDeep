"""Engineering Intelligence on PostgreSQL (migration 0045): FORCE RLS on engineering_repositories for the NOSUPERUSER
NOBYPASSRLS role, tenant isolation, up/down/up with archive. Skipped unless TEST_DATABASE_URL is a disposable
PostgreSQL (run through the locked runner). Name contains 'pg' so `-k "not postgres"` does NOT deselect it; the
`scratch` fixture skips it when no database is configured."""
import secrets

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.enterprise_core import RLS_PROTECTED_TABLES, rls_policy_problems
from tests.test_task_journey_migration import alembic, q, scoped, scratch, seed_org_user, tables  # noqa: F401

REV, PREV = "0045_engineering_intelligence", "0044_ai_gateway"
ARCH = "__0045_archive_engineering_repositories"
INSERT = ("INSERT INTO engineering_repositories (organization_id, name, provider, root_key, relative_path, classification, "
          "status, created_at, updated_at) VALUES (:o, :n, 'local', 'main', 'repoA', 'internal', 'active', now(), now())")


def test_0045_up_down_up_archives_and_drops_columns(scratch):  # noqa: F811
    s = scratch
    alembic(s, "upgrade", "head")
    assert "engineering_repositories" in tables(s)
    cols = lambda t: {r[0] for r in q(s, "SELECT column_name FROM information_schema.columns WHERE table_name = :t", t=t)}  # noqa: E731
    assert "details" in cols("task_plans") and "details" in cols("task_steps")
    alembic(s, "downgrade", PREV)                                            # empty table: dropped, no archive
    assert "engineering_repositories" not in tables(s) and ARCH not in tables(s)
    assert "details" not in cols("task_plans") and "details" not in cols("task_steps")
    alembic(s, "upgrade", "head")
    (org,), _ = seed_org_user(s)
    q(s, INSERT, o=org, n="R1")
    alembic(s, "downgrade", PREV)
    assert "engineering_repositories" not in tables(s) and ARCH in tables(s)
    assert q(s, f"SELECT name FROM {ARCH}") == [("R1",)]
    alembic(s, "upgrade", "head")
    assert "engineering_repositories" in tables(s)


@pytest.fixture
def app_db(scratch):  # noqa: F811
    s = scratch
    alembic(s, "upgrade", "head")
    role, pw = "aurora_e_" + secrets.token_hex(3), secrets.token_hex(12)
    s["roles"].append(role)
    q(s, f"CREATE ROLE {role} LOGIN PASSWORD '{pw}' NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION")
    q(s, f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}")
    q(s, f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}")
    (a, b), user = seed_org_user(s, 2)
    q(s, INSERT, o=a, n="A-repo")
    q(s, INSERT, o=b, n="B-repo")
    eng = create_engine(make_url(s["url"]).set(username=role, password=pw))
    yield s, eng, a, b
    eng.dispose()


def test_rls_forced_strict_and_tenant_isolated(app_db):
    s, eng, a, b = app_db
    with eng.connect() as c:
        assert c.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one() == (False, False)
        assert "engineering_repositories" in RLS_PROTECTED_TABLES and rls_policy_problems(c) == []
    assert q(s, "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'engineering_repositories'") == [(True, True)]
    assert q(s, "SELECT count(*) FROM pg_policies WHERE tablename = 'engineering_repositories' AND policyname = 'tenant_isolation'")[0][0] == 1
    with eng.begin() as c:                                                    # unscoped: nothing visible
        assert c.execute(text("SELECT count(*) FROM engineering_repositories")).scalar() == 0
    for org, name in ((a, "A-repo"), (b, "B-repo")):                          # tenant A cannot see B and vice versa
        with eng.begin() as c:
            scoped(c, org)
            assert [r[0] for r in c.execute(text("SELECT name FROM engineering_repositories"))] == [name]
    with eng.begin() as c:                                                    # cannot write into another tenant
        scoped(c, a)
        with pytest.raises(DBAPIError, match="row-level security"):
            c.execute(text(INSERT), {"o": b, "n": "evil"})
    with eng.begin() as c:                                                    # check constraints + unique (org, name)
        scoped(c, a)
        with pytest.raises(IntegrityError):
            c.execute(text(INSERT), {"o": a, "n": "A-repo"})
