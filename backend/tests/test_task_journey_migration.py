"""Migration 0042 (task journey persistence) on a scratch PostgreSQL database: backfill, constraints, append-only
triggers, RLS as a NOSUPERUSER NOBYPASSRLS role, tenant-aware FKs, archiving downgrade, re-upgrade.
Skipped unless TEST_DATABASE_URL points at a disposable PostgreSQL server."""
import os
import secrets

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.conftest import make_scratch_database, run_alembic

REV, PREV = "0042_task_journey_persistence", "0041_strict_rls"
NEW_TABLES = ("task_events", "task_plans", "task_steps", "execution_artifacts", "verification_records",
              "kernel_consumed_decisions", "workflow_history_events", "workflow_activity_results")
IMMUTABLE = {"task_events", "execution_artifacts", "verification_records", "workflow_history_events",
             "workflow_activity_results"}
LEGACY = {"pending": "CREATED", "approved": "APPROVED", "rejected": "REJECTED", "in_progress": "EXECUTING",
          "completed": "COMPLETED"}


@pytest.fixture
def scratch():
    base = os.getenv("TEST_DATABASE_URL")
    if not base:
        pytest.skip("requires disposable PostgreSQL TEST_DATABASE_URL")
    url, drop = make_scratch_database(base)
    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    holder = {"url": url, "engine": engine, "roles": []}
    try:
        yield holder
    finally:
        engine.dispose()
        drop()
        admin = create_engine(make_url(base).set(database="postgres"), isolation_level="AUTOCOMMIT")
        with admin.connect() as c:
            for role in holder["roles"]:
                c.execute(text(f"DROP ROLE IF EXISTS {role}"))
        admin.dispose()


def alembic(s, *args):
    r = run_alembic(s["url"], *args)
    assert r.returncode == 0, " ".join(args) + "\n" + r.stdout + "\n" + r.stderr
    return r


def q(s, sql, **p):
    with s["engine"].connect() as c:
        res = c.execute(text(sql), p)
        return res.fetchall() if res.returns_rows else None


def tables(s):
    return {r[0] for r in q(s, "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}


def seed_org_user(s, n=1):
    for i in range(n):
        q(s, "INSERT INTO companies (name, created_at) VALUES (:n, now())", n=f"C{i}")
    q(s, "INSERT INTO users (email, full_name, password_hash, is_active, token_version, mfa_enabled, created_at) "
         "VALUES ('u@t.local', 'u', 'x', true, 0, false, now())")
    return [r[0] for r in q(s, "SELECT id FROM companies ORDER BY id")], q(s, "SELECT id FROM users")[0][0]


def add_task(s, org, user, status, title=None):
    return q(s, "INSERT INTO tasks (company_id, title, description, status, priority, created_by, created_at, updated_at) "
                "VALUES (:o, :t, '', :st, 'medium', :u, now(), now()) RETURNING id",
             o=org, t=title or status, st=status, u=user)[0][0]


def test_upgrade_from_0041_backfills_every_legacy_status_and_downgrade_archives(scratch):
    s = scratch
    alembic(s, "upgrade", "head")
    alembic(s, "downgrade", PREV)
    now = tables(s)
    assert not (set(NEW_TABLES) & now) and not any(t.endswith("__0042_archive") for t in now)   # empty: dropped, no archive
    assert "journey_state" not in {r[0] for r in q(s, "SELECT column_name FROM information_schema.columns WHERE table_name = 'tasks'")}
    (org,), user = seed_org_user(s)
    ids = {st: add_task(s, org, user, st) for st in LEGACY}
    alembic(s, "upgrade", "head")                                      # a REAL upgrade from 0041 data
    got = dict(q(s, "SELECT status, journey_state FROM tasks"))
    assert got == LEGACY
    assert set(NEW_TABLES) <= tables(s)
    with pytest.raises(IntegrityError):                                # CHECK pins status to journey_state
        q(s, "UPDATE tasks SET status = 'approved' WHERE id = :i", i=ids["pending"])
    with pytest.raises(IntegrityError):
        q(s, "UPDATE tasks SET journey_state = 'BOGUS' WHERE id = :i", i=ids["pending"])
    assert q(s, "SELECT journey_state FROM tasks WHERE id = :i", i=ids["pending"]) == [("CREATED",)]
    # write history, then downgrade: non-empty tables are archived, empty ones dropped, nothing silently lost
    q(s, "UPDATE tasks SET journey_state = 'FAILED', status = 'rejected' WHERE id = :i", i=ids["pending"])
    q(s, "INSERT INTO task_events (organization_id, task_id, seq, event_type, operation, to_state, to_status, occurred_at) "
         "VALUES (:o, :t, 1, 'task.created', 'created', 'CREATED', 'pending', now())", o=org, t=ids["pending"])
    q(s, "INSERT INTO kernel_consumed_decisions VALUES ('d1', NULL, now())")
    q(s, "INSERT INTO workflow_history_events VALUES (:o, 'wf1', 0, 'workflow_started', '{}', 'ts', '', 'h')", o=str(org))
    alembic(s, "downgrade", PREV)
    now = tables(s)
    assert not (set(NEW_TABLES) & now)
    assert {"task_events__0042_archive", "kernel_consumed_decisions__0042_archive",
            "workflow_history_events__0042_archive", "tasks_journey__0042_archive"} <= now
    assert not ({"task_plans__0042_archive", "task_steps__0042_archive", "execution_artifacts__0042_archive",
                 "verification_records__0042_archive"} & now)
    assert q(s, "SELECT count(*) FROM task_events__0042_archive")[0][0] == 1
    assert q(s, "SELECT decision_id FROM kernel_consumed_decisions__0042_archive") == [("d1",)]
    arch = {r[0]: r[1] for r in q(s, "SELECT task_id, journey_state FROM tasks_journey__0042_archive")}
    assert arch[ids["pending"]] == "FAILED" and arch[ids["completed"]] == "COMPLETED" and len(arch) == 5
    assert q(s, "SELECT count(*) FROM tasks")[0][0] == 5                                     # tasks untouched
    assert "uq_tasks_company_id_id" not in {r[0] for r in q(s, "SELECT conname FROM pg_constraint")}
    # re-upgrade works (index/constraint names do not collide with the archives) and a second downgrade archives again
    alembic(s, "upgrade", "head")
    # the FAILED task was closed as status 'rejected': re-derivation gives REJECTED (the precise FAILED is in the archive)
    rederived = {i: j for i, j in q(s, "SELECT id, journey_state FROM tasks")}
    assert rederived == {**{ids[st]: LEGACY[st] for st in LEGACY}, ids["pending"]: "REJECTED"}
    q(s, "INSERT INTO kernel_consumed_decisions VALUES ('d2', NULL, now())")
    alembic(s, "downgrade", PREV)
    assert {"kernel_consumed_decisions__0042_archive", "kernel_consumed_decisions__0042_archive_2"} <= tables(s)
    alembic(s, "upgrade", "head")


def test_upgrade_refuses_an_unknown_legacy_status(scratch):
    s = scratch
    alembic(s, "upgrade", "head")
    alembic(s, "downgrade", PREV)
    (org,), user = seed_org_user(s)
    add_task(s, org, user, "pending"); add_task(s, org, user, "archived")
    r = run_alembic(s["url"], "upgrade", "head")
    assert r.returncode != 0 and "refusing to guess" in (r.stdout + r.stderr)
    assert "journey_state" not in {c[0] for c in q(s, "SELECT column_name FROM information_schema.columns WHERE table_name = 'tasks'")}
    q(s, "DELETE FROM tasks WHERE status = 'archived'")
    alembic(s, "upgrade", "head")


@pytest.fixture
def app_db(scratch):
    s = scratch
    alembic(s, "upgrade", "head")
    role, pw = "aurora_j_" + secrets.token_hex(3), secrets.token_hex(12)
    s["roles"].append(role)
    q(s, f"CREATE ROLE {role} LOGIN PASSWORD '{pw}' NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION")
    q(s, f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}")
    q(s, f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}")
    (a, b), user = seed_org_user(s, 2)
    ta, tb = add_task(s, a, user, "pending"), add_task(s, b, user, "pending")
    for org, t in ((a, ta), (b, tb)):
        q(s, "INSERT INTO task_events (organization_id, task_id, seq, event_type, operation, to_state, to_status, occurred_at) "
             "VALUES (:o, :t, 1, 'task.created', 'created', 'CREATED', 'pending', now())", o=org, t=t)
        q(s, "INSERT INTO execution_artifacts (id, organization_id, task_id, kind, sha256, created_at) "
             "VALUES (:i, :o, :t, 'report', :h, now())", i=f"art-{org}", o=org, t=t, h="a" * 64)
        q(s, "INSERT INTO verification_records (id, organization_id, task_id, verifier, verifier_kind, subject_digest, verdict, created_at) "
             "VALUES (:i, :o, :t, 'v', 'rule', :h, 'pass', now())", i=f"ver-{org}", o=org, t=t, h="a" * 64)
        q(s, "INSERT INTO workflow_history_events VALUES (:o, 'wf', 0, 'workflow_started', '{}', 'ts', '', 'h')", o=str(org))
        q(s, "INSERT INTO workflow_activity_results VALUES (:o, 'k', '{}')", o=str(org))
    url = make_url(s["url"]).set(username=role, password=pw)
    eng = create_engine(url)
    yield s, eng, a, b, ta, tb, user
    eng.dispose()


def scoped(conn, org):
    conn.execute(text("SELECT set_config('app.current_org_id', :o, true)"), {"o": str(org)})


def test_append_only_triggers_reject_update_and_delete_for_every_role(app_db):
    s, eng, a, b, ta, tb, user = app_db
    stmts = {"task_events": "SET reason = 'x'", "execution_artifacts": "SET content = 'x'",
             "verification_records": "SET verdict = 'fail'", "workflow_history_events": "SET data = '{}'",
             "workflow_activity_results": "SET result = '{}'"}
    for table in IMMUTABLE:
        with pytest.raises(DBAPIError, match="append-only"):                      # owner (superuser here) too
            q(s, f"UPDATE {table} {stmts[table]}")
        with pytest.raises(DBAPIError, match="append-only"):
            q(s, f"DELETE FROM {table}")
        with eng.begin() as c:                                                    # the application role, in its tenant
            scoped(c, a)
            with pytest.raises(DBAPIError, match="append-only"):
                c.execute(text(f"UPDATE {table} {stmts[table]}"))
        with eng.begin() as c:
            scoped(c, a)
            with pytest.raises(DBAPIError, match="append-only"):
                c.execute(text(f"DELETE FROM {table}"))
    assert q(s, "SELECT count(*) FROM task_events")[0][0] == 2
    # the mutable tables are not protected by the trigger
    q(s, "INSERT INTO task_plans (organization_id, task_id, version, source, content_digest, created_at) "
         "VALUES (:o, :t, 1, 'test', 'd', now())", o=a, t=ta)
    q(s, "UPDATE task_plans SET summary = 's'")


def test_rls_is_forced_strict_and_the_app_role_cannot_bypass_it(app_db):
    s, eng, a, b, ta, tb, user = app_db
    with eng.connect() as c:
        assert c.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one() == (False, False)
    for table in ("task_events", "task_plans", "task_steps", "execution_artifacts", "verification_records",
                  "workflow_history_events", "workflow_activity_results"):
        flags = q(s, "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t", t=table)
        assert flags == [(True, True)], table
        assert q(s, "SELECT count(*) FROM pg_policies WHERE tablename = :t AND policyname = 'tenant_isolation'", t=table)[0][0] == 1
    counts = {"task_events": 1, "execution_artifacts": 1, "verification_records": 1, "workflow_history_events": 1,
              "workflow_activity_results": 1}
    with eng.begin() as c:                                         # unscoped: nothing visible
        for table in counts:
            assert c.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0, table
    for org, other in ((a, b), (b, a)):
        with eng.begin() as c:
            scoped(c, org)
            for table, n in counts.items():
                assert c.execute(text(f"SELECT count(*) FROM {table}")).scalar() == n, table
            assert c.execute(text("SELECT count(*) FROM task_events WHERE organization_id = :o"), {"o": other}).scalar() == 0
    # cannot write into another tenant, nor unscoped
    with eng.begin() as c:
        scoped(c, a)
        with pytest.raises(DBAPIError, match="row-level security"):
            c.execute(text("INSERT INTO task_events (organization_id, task_id, seq, event_type, operation, to_state, to_status, occurred_at) "
                           "VALUES (:o, :t, 2, 'x', 'x', 'CREATED', 'pending', now())"), {"o": b, "t": tb})
    with eng.begin() as c:
        with pytest.raises(DBAPIError, match="row-level security"):
            c.execute(text("INSERT INTO task_plans (organization_id, task_id, version, source, content_digest, created_at) "
                           "VALUES (:o, :t, 1, 'x', 'd', now())"), {"o": a, "t": ta})
    for sql in ("INSERT INTO workflow_history_events VALUES (:o, 'wf2', 0, 't', '{}', 'ts', '', 'h')",
                "INSERT INTO workflow_activity_results VALUES (:o, 'k2', '{}')"):
        with eng.begin() as c:
            scoped(c, a)
            with pytest.raises(DBAPIError, match="row-level security"):
                c.execute(text(sql), {"o": str(b)})
    with eng.begin() as c:                                         # in-tenant insert works
        scoped(c, a)
        c.execute(text("INSERT INTO task_events (organization_id, task_id, seq, event_type, operation, to_state, to_status, occurred_at) "
                       "VALUES (:o, :t, 2, 'x', 'x', 'CREATED', 'pending', now())"), {"o": a, "t": ta})
    # the explicit system flag is the only cross-tenant path
    with eng.begin() as c:
        c.execute(text("SELECT set_config('app.rls_system', 'on', true)"))
        assert c.execute(text("SELECT count(*) FROM task_events")).scalar() == 3


def test_tenant_aware_foreign_keys_and_restrict(app_db):
    s, eng, a, b, ta, tb, user = app_db
    for sql in ("INSERT INTO task_events (organization_id, task_id, seq, event_type, operation, to_state, to_status, occurred_at) "
                "VALUES (:o, :t, 9, 'x', 'x', 'CREATED', 'pending', now())",
                "INSERT INTO task_plans (organization_id, task_id, version, source, content_digest, created_at) "
                "VALUES (:o, :t, 9, 'x', 'd', now())",
                "INSERT INTO execution_artifacts (id, organization_id, task_id, kind, sha256, created_at) "
                "VALUES ('bad', :o, :t, 'k', 'h', now())",
                "INSERT INTO verification_records (id, organization_id, task_id, verifier, verifier_kind, subject_digest, verdict, created_at) "
                "VALUES ('bad', :o, :t, 'v', 'r', 'h', 'pass', now())"):
        with pytest.raises(IntegrityError, match="foreign key"):     # org A row pointing at org B's task, even for the owner
            q(s, sql, o=a, t=tb)
    with pytest.raises(IntegrityError, match="foreign key"):         # artifact of org B referenced by a verification of org A
        q(s, "INSERT INTO verification_records (id, organization_id, task_id, artifact_id, verifier, verifier_kind, subject_digest, verdict, created_at) "
             "VALUES ('x', :o, :t, :art, 'v', 'r', 'h', 'pass', now())", o=a, t=ta, art=f"art-{b}")
    with pytest.raises(IntegrityError, match="verdict"):
        q(s, "INSERT INTO verification_records (id, organization_id, task_id, verifier, verifier_kind, subject_digest, verdict, created_at) "
             "VALUES ('y', :o, :t, 'v', 'r', 'h', 'maybe', now())", o=a, t=ta)
    with pytest.raises(IntegrityError, match="foreign key"):         # history is never silently cascaded away
        q(s, "DELETE FROM tasks WHERE id = :t", t=ta)
    pid = q(s, "INSERT INTO task_plans (organization_id, task_id, version, source, content_digest, created_at) "
               "VALUES (:o, :t, 1, 'x', 'd', now()) RETURNING id", o=a, t=ta)[0][0]
    with pytest.raises(IntegrityError, match="foreign key"):         # a step of org B cannot hang off org A's plan
        q(s, "INSERT INTO task_steps (organization_id, plan_id, task_id, position, title, created_at, updated_at) "
             "VALUES (:o, :p, :t, 1, 's', now(), now())", o=b, p=pid, t=tb)
