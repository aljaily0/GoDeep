"""Migration 0050 on PostgreSQL: consumer inbox (FORCE RLS, append-only, idempotent insert), requeue evidence table, TRUNCATE guards,
outbox dead-letter index; up/down/up with archives; the consumer against the NOSUPERUSER NOBYPASSRLS role. Skipped unless TEST_DATABASE_URL
is a disposable PostgreSQL (run through the locked runner). Test names contain 'postgres' so `-k postgres` selects them."""
import json
import secrets
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import sessionmaker

from app.enterprise_core import RLS_PROTECTED_TABLES, rls_policy_problems
from app.event_consumer import EventConsumer
from tests.event_helpers import FakeStreamRedis
from tests.test_task_journey_migration import alembic, q, scoped, scratch, seed_org_user, tables  # noqa: F401

PREV = "0049_execution_identity"
NEW_TABLES = ("processed_events", "outbox_requeue_events", "consumer_aggregate_cursors")
GUARDED = ("task_events", "execution_artifacts", "verification_records", "workflow_history_events", "workflow_activity_results",
           "ai_usage_records", "ai_egress_audit", "ai_platform_provider_events", "processed_events", "outbox_requeue_events")
INS_INBOX = ("INSERT INTO processed_events (consumer_name, event_id, organization_id, event_type, processed_at) "
             "VALUES ('c1', :e, :o, 'aurora.task.started.v1', now())")
INS_ON_CONFLICT = INS_INBOX + " ON CONFLICT (consumer_name, event_id) DO NOTHING"
INS_REQUEUE = ("INSERT INTO outbox_requeue_events (outbox_event_id, organization_id, actor_role, outcome, reason, created_at) "
               "VALUES (:e, :o, 'platform_operator', 'applied', 'r', now())")
INS_CURSOR = ("INSERT INTO consumer_aggregate_cursors (consumer_name, organization_id, aggregate_type, aggregate_id, last_seq, updated_at) "
              "VALUES ('c1', :o, 'task', '1', 3, now())")
INS_OUTBOX = ("INSERT INTO outbox_events (id, organization_id, event_type, aggregate_type, aggregate_id, payload, correlation_id, "
              "created_at) VALUES (:id, :o, 'aurora.task.started.v1', 'task', '1', :p, '', now())")


def triggers(s, table):
    return {r[0] for r in q(s, "SELECT tgname FROM pg_trigger WHERE tgrelid = to_regclass(:t) AND NOT tgisinternal", t=table)}


def test_postgres_0050_backfills_aggregate_seq_in_relay_order_and_is_idempotent(scratch):  # noqa: F811
    s = scratch
    alembic(s, "upgrade", PREV)
    (a, b), user = seed_org_user(s, 2)
    ids = {}
    for org, agg in ((a, "1"), (a, "1"), (a, "2"), (a, "1"), (b, "1")):                # seq order: 1,2,3,4,5 (sequence default)
        i = str(uuid.uuid4())
        ids.setdefault((org, agg), []).append(i)
        q(s, "INSERT INTO outbox_events (id, organization_id, event_type, aggregate_type, aggregate_id, payload, correlation_id, created_at) "
             "VALUES (:i, :o, 'aurora.task.started.v1', 'task', :g, '{}', '', now())", i=i, o=org, g=agg)
    alembic(s, "upgrade", "head")
    got = {(o, g, i): v for i, o, g, v in q(s, "SELECT id, organization_id, aggregate_id, aggregate_seq FROM outbox_events")}
    for (org, agg), lst in ids.items():
        assert [got[(org, agg, i)] for i in lst] == list(range(1, len(lst) + 1)), (org, agg)
    alembic(s, "downgrade", PREV)
    alembic(s, "upgrade", "head")                                            # up/down/up: the backfill is reproducible
    assert sorted(v for *_, v in q(s, "SELECT id, organization_id, aggregate_id, aggregate_seq FROM outbox_events")) == [1, 1, 1, 2, 3]


def test_postgres_0050_up_down_up_archives_non_empty_tables_and_removes_exactly_what_it_added(scratch):  # noqa: F811
    s = scratch
    alembic(s, "upgrade", "head")
    assert set(NEW_TABLES) <= tables(s)
    for t in GUARDED:
        assert f"trg_{t}_no_truncate" in triggers(s, t), t
    assert q(s, "SELECT count(*) FROM information_schema.columns WHERE table_name = 'outbox_events' AND column_name = 'aggregate_seq'")[0][0] == 1
    assert q(s, "SELECT count(*) FROM pg_constraint WHERE conname = 'uq_outbox_aggregate_seq'")[0][0] == 1
    assert q(s, "SELECT to_regclass('ix_outbox_dead_letter_aggregate') IS NOT NULL")[0][0] is True
    alembic(s, "downgrade", PREV)                                            # empty new tables: dropped, no archive
    assert not set(NEW_TABLES) & tables(s) and not {t for t in tables(s) if t.endswith("__0050_archive")}
    for t in GUARDED[:8]:
        assert f"trg_{t}_no_truncate" not in triggers(s, t), t
    assert q(s, "SELECT to_regclass('ix_outbox_dead_letter_aggregate') IS NULL")[0][0] is True
    assert q(s, "SELECT count(*) FROM information_schema.columns WHERE table_name = 'outbox_events' AND column_name = 'aggregate_seq'")[0][0] == 0
    assert q(s, "SELECT count(*) FROM pg_constraint WHERE conname = 'uq_outbox_aggregate_seq'")[0][0] == 0
    assert q(s, "SELECT to_regprocedure('event_inbox_append_only()') IS NULL")[0][0] is True
    # the earlier UPDATE/DELETE guards are untouched by the downgrade
    assert "trg_task_events_append_only" in triggers(s, "task_events")
    alembic(s, "upgrade", "head")
    (org,), user = seed_org_user(s)
    q(s, INS_INBOX, e=str(uuid.uuid4()), o=org)
    q(s, INS_REQUEUE, e=str(uuid.uuid4()), o=org)
    q(s, INS_CURSOR, o=org)
    alembic(s, "downgrade", PREV)                                            # non-empty: copied then dropped
    assert {f"{t}__0050_archive" for t in NEW_TABLES} <= tables(s)
    assert q(s, "SELECT count(*) FROM processed_events__0050_archive")[0][0] == 1
    assert q(s, "SELECT count(*) FROM outbox_requeue_events__0050_archive")[0][0] == 1
    assert q(s, "SELECT count(*) FROM consumer_aggregate_cursors__0050_archive")[0][0] == 1
    alembic(s, "upgrade", "head")
    assert set(NEW_TABLES) <= tables(s)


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
    eng = create_engine(make_url(s["url"]).set(username=role, password=pw))
    yield s, eng, a, b, user
    eng.dispose()


def test_postgres_processed_events_is_force_rls_strict_and_in_the_protected_list(app_db):
    s, eng, a, b, user = app_db
    assert "processed_events" in RLS_PROTECTED_TABLES
    with eng.connect() as c:
        assert c.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one() == (False, False)
        assert rls_policy_problems(c) == []
    assert q(s, "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'processed_events'") == [(True, True)]
    assert q(s, "SELECT relrowsecurity FROM pg_class WHERE relname = 'outbox_requeue_events'") == [(False,)]   # platform-wide
    ea, eb = str(uuid.uuid4()), str(uuid.uuid4())
    with eng.begin() as c:
        scoped(c, a)
        c.execute(text(INS_INBOX), {"e": ea, "o": a})
    with eng.begin() as c:
        scoped(c, b)
        c.execute(text(INS_INBOX), {"e": eb, "o": b})
    with eng.begin() as c:                                                    # unscoped sees nothing
        assert c.execute(text("SELECT count(*) FROM processed_events")).scalar() == 0
    with eng.begin() as c:
        scoped(c, a)
        assert [r[0] for r in c.execute(text("SELECT event_id FROM processed_events"))] == [ea]
    with eng.begin() as c:                                                    # cannot write another tenant's inbox row
        scoped(c, a)
        with pytest.raises(DBAPIError, match="row-level security"):
            c.execute(text(INS_INBOX), {"e": str(uuid.uuid4()), "o": b})
    with eng.begin() as c:                                                    # idempotent insert: the duplicate is a no-op
        scoped(c, a)
        assert c.execute(text(INS_ON_CONFLICT), {"e": ea, "o": a}).rowcount == 0
        assert c.execute(text(INS_ON_CONFLICT), {"e": str(uuid.uuid4()), "o": a}).rowcount == 1
    with eng.begin() as c:
        scoped(c, a)
        with pytest.raises(IntegrityError):                                   # plain duplicate hits the (consumer, event) key
            c.execute(text(INS_INBOX), {"e": ea, "o": a})


def test_postgres_consumer_cursor_is_force_rls_and_tenant_isolated(app_db):
    s, eng, a, b, user = app_db
    assert "consumer_aggregate_cursors" in RLS_PROTECTED_TABLES
    assert q(s, "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'consumer_aggregate_cursors'") == [(True, True)]
    with eng.begin() as c:
        scoped(c, a)
        c.execute(text(INS_CURSOR), {"o": a})
    with eng.begin() as c:
        scoped(c, b)
        assert c.execute(text("SELECT count(*) FROM consumer_aggregate_cursors")).scalar() == 0
    with eng.begin() as c:
        scoped(c, b)
        with pytest.raises(DBAPIError, match="row-level security"):
            c.execute(text(INS_CURSOR), {"o": a})
    with eng.begin() as c:                                                   # unscoped: nothing visible
        assert c.execute(text("SELECT count(*) FROM consumer_aggregate_cursors")).scalar() == 0


def test_postgres_inbox_and_requeue_evidence_are_append_only_and_truncate_is_guarded_everywhere(app_db):
    s, eng, a, b, user = app_db
    ev = str(uuid.uuid4())
    q(s, INS_INBOX, e=ev, o=a)
    q(s, INS_REQUEUE, e=ev, o=a)
    for table, upd in (("processed_events", "SET event_type = 'x'"), ("outbox_requeue_events", "SET reason = 'x'")):
        with pytest.raises(DBAPIError, match="append-only"):                  # owner too
            q(s, f"UPDATE {table} {upd}")
        with pytest.raises(DBAPIError, match="append-only"):
            q(s, f"DELETE FROM {table}")
    for table in GUARDED:
        with pytest.raises(DBAPIError, match="append-only"):
            q(s, f"TRUNCATE {table} CASCADE")
    with eng.begin() as c:                                                    # the runtime role cannot even try (no TRUNCATE grant)
        scoped(c, a)
        with pytest.raises(DBAPIError, match="append-only|permission denied"):
            c.execute(text("DELETE FROM processed_events"))
    with pytest.raises(DBAPIError, match="permission denied"):
        with eng.begin() as c:
            c.execute(text("TRUNCATE processed_events"))
    assert q(s, "SELECT count(*) FROM processed_events")[0][0] == 1
    assert q(s, "SELECT count(*) FROM outbox_requeue_events")[0][0] == 1
    with pytest.raises(IntegrityError):                                       # outcome check constraint
        q(s, INS_REQUEUE.replace("'applied'", "'bogus'"), e=ev, o=a)


def _envelope(event_id, org, payload_org=None):
    payload = {"task_id": 1, "organization_id": payload_org or org, "operation": "started", "seq": 1,
               "from_state": "approved", "to_state": "executing"}
    return {"event_id": event_id, "event_type": "aurora.task.started.v1", "organization_id": str(org),
            "aggregate_type": "task", "aggregate_id": "1", "correlation_id": "", "payload": json.dumps(payload),
            "schema_version": "1", "occurred_at": "2026-01-01T00:00:00+00:00", "producer": "aurora-backend", "aggregate_seq": "1"}


def test_postgres_consumer_under_the_runtime_role_dedupes_and_rejects_cross_tenant_forgery(app_db):
    s, eng, a, b, user = app_db
    real = str(uuid.uuid4())
    q(s, INS_OUTBOX, id=real, o=a, p=_envelope(real, a)["payload"])
    seen = []

    def handler(db, envelope):
        seen.append((envelope.event_id, envelope.organization_id,
                     db.execute(text("SELECT count(*) FROM outbox_events")).scalar()))     # RLS: only this tenant's rows are visible
    Session = sessionmaker(bind=eng, expire_on_commit=False)
    r = FakeStreamRedis()
    r.xadd("aurora:events", _envelope(real, a))
    r.xadd("aurora:events", _envelope(real, a))                                # duplicate delivery
    r.xadd("aurora:events", _envelope(real, b))                                # the same event id forged as tenant B's
    c = EventConsumer(r, Session, name="pg-consumer", stream="aurora:events", claim_min_idle_ms=0,
                      handlers={"aurora.task.started.v1": handler})
    assert c.run_once() == {"processed": 1, "duplicate": 1, "rejected": 1}
    assert seen == [(real, a, 1)]
    assert r.entries("aurora:events:poison")[0][1]["reason"] == "origin_not_found"
    assert q(s, "SELECT organization_id, consumer_name FROM processed_events") == [(a, "pg-consumer")]
    assert r.pending("aurora:events", "aurora-consumers") == []
