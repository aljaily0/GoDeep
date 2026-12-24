"""Engineering EXECUTION on PostgreSQL (migration 0046): execution_profile column up/down/up and tenant isolation (FORCE RLS)
still strict for a NOSUPERUSER NOBYPASSRLS role. Skipped unless TEST_DATABASE_URL is a disposable PostgreSQL (locked runner).
Name contains 'pg' so `-k "not postgres"` does NOT deselect it; the `scratch` fixture skips it when no database is configured.
NOT covered here (documented gap): a concurrent double start on PostgreSQL (serialised by the running-execution check and the
task CAS transition; exercised single-threaded in test_engineering_execution_flow.py)."""
import secrets

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from tests.test_task_journey_migration import alembic, q, scoped, scratch, seed_org_user  # noqa: F401

REV, PREV = "0046_engineering_execution", "0045_engineering_intelligence"
INSERT = ("INSERT INTO engineering_repositories (organization_id, name, provider, root_key, relative_path, classification, "
          "status, execution_profile, created_at, updated_at) VALUES (:o, :n, 'local', 'main', 'repoA', 'internal', 'active', "
          ":p, now(), now())")


def cols(s):
    return {r[0] for r in q(s, "SELECT column_name FROM information_schema.columns WHERE table_name = 'engineering_repositories'")}


def test_0046_up_down_up_adds_and_drops_execution_profile(scratch):  # noqa: F811
    s = scratch
    alembic(s, "upgrade", "head")
    assert "execution_profile" in cols(s)
    (org,), _ = seed_org_user(s)
    q(s, INSERT, o=org, n="R1", p="python-unittest")
    alembic(s, "downgrade", PREV)
    assert "execution_profile" not in cols(s) and "engineering_repositories" in {r[0] for r in q(
        s, "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")}
    assert q(s, "SELECT name FROM engineering_repositories") == [("R1",)]          # existing rows survive the downgrade
    alembic(s, "upgrade", "head")
    assert "execution_profile" in cols(s)
    assert q(s, "SELECT execution_profile FROM engineering_repositories") == [(None,)]


def test_rls_strict_with_execution_profile(scratch):  # noqa: F811
    s = scratch
    alembic(s, "upgrade", "head")
    role, pw = "aurora_x_" + secrets.token_hex(3), secrets.token_hex(12)
    s["roles"].append(role)
    q(s, f"CREATE ROLE {role} LOGIN PASSWORD '{pw}' NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION")
    q(s, f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}")
    q(s, f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}")
    (a, b), _ = seed_org_user(s, 2)
    q(s, INSERT, o=a, n="A-repo", p="python-unittest")
    q(s, INSERT, o=b, n="B-repo", p=None)
    eng = create_engine(make_url(s["url"]).set(username=role, password=pw))
    try:
        for org, name, prof in ((a, "A-repo", "python-unittest"), (b, "B-repo", None)):
            with eng.begin() as c:
                scoped(c, org)
                assert c.execute(text("SELECT name, execution_profile FROM engineering_repositories")).all() == [(name, prof)]
        with eng.begin() as c:
            scoped(c, a)
            with pytest.raises(DBAPIError, match="row-level security"):
                c.execute(text(INSERT), {"o": b, "n": "evil", "p": "python-unittest"})
    finally:
        eng.dispose()
