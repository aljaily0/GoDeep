"""Phase 7 WP1: the runnable event consumer (app/event_consumer_worker.py) and its first real handler (app/event_handlers.py).

Lifecycle (config bounds, fail-closed startup, graceful stop with the in-flight message finished, bounded drain, health endpoints,
XAUTOCLAIM cursor iteration), metrics, the real approval-requested handler (notification created once, duplicate / redelivery safe,
tenant isolation, kill/restart recovery) on SQLite and PostgreSQL (`env` fixture), plus PostgreSQL-only tests (names contain 'postgres')
for notifications RLS / migration 0051 and for the handler's transactional idempotency under the NOSUPERUSER runtime role.
In-memory stream (FakeStreamRedis): the real-Redis integration is a separate work package."""
import json
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import replace

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app.enterprise_core import RLS_PROTECTED_TABLES, relay_outbox_events_once
from app.event_consumer import EventConsumer
from app.event_consumer_worker import (EXIT_DB, EXIT_DRAIN, EXIT_OK, EXIT_REDIS, ConfigError, ConsumerService, StartupError,
                                       WorkerConfig)
from app.event_handlers import APPROVAL_REQUESTED, CONSUMER_NAME, HANDLERS
from app.models import Membership, Notification, ProcessedEvent
from tests.event_helpers import FakeStreamRedis, make_event
from tests.test_enterprise_core import env, post_approval  # noqa: F401  (fixture; the PostgreSQL parameter runs in the PG profile)
from tests.test_event_inbox_pg import app_db  # noqa: F401
from tests.test_task_journey_migration import alembic, q, scoped, scratch  # noqa: F401

STREAM, GROUP = "aurora:events", "aurora-consumers"
TASK_TYPE = "aurora.task.started.v1"


def config(**kw):
    base = dict(name=CONSUMER_NAME, consumer_id="c1", claim_min_idle_ms=0, health_host="127.0.0.1", health_port=0, block_ms=0,
                drain_seconds=5, startup_retries=3, startup_delay_seconds=0.01)
    base.update(kw)
    return WorkerConfig(**base)


def sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def notifications(Session, org=None):
    with Session() as db:
        stmt = select(Notification.company_id, Notification.user_id, Notification.title, Notification.body)
        if org is not None:
            stmt = stmt.where(Notification.company_id == org)
        return db.execute(stmt.order_by(Notification.id)).all()


def inbox(Session):
    with Session() as db:
        return db.execute(select(ProcessedEvent.consumer_name, ProcessedEvent.event_id)).all()


def publish_task(Session, redis, org, aggregate_id=1, op="started", seq=1):
    with Session() as db:
        make_event(db, org, aggregate_id=aggregate_id, op=op, seq=seq)
        assert relay_outbox_events_once(db, redis) >= 1


def request_approval(client, h, org, key):
    r = post_approval(client, org, h["admin_a"], key=key)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def relay(Session, redis):
    with Session() as db:
        return relay_outbox_events_once(db, redis)


# ---------------------------------------------------------------------------------------------------- configuration
def test_config_defaults_are_valid_and_bounds_are_enforced():
    c = WorkerConfig.from_env({})
    assert (c.name, c.batch, c.block_ms, c.max_deliveries) == (CONSUMER_NAME, 10, 2000, 5) and c.consumer_id
    c = WorkerConfig.from_env({"AURORA_EVENT_CONSUMER_BATCH": "50", "AURORA_EVENT_CONSUMER_NAME": "x", "AURORA_EVENT_CONSUMER_HEALTH_PORT": "9300"})
    assert (c.batch, c.name, c.health_port) == (50, "x", 9300)
    for key, bad in (("BATCH", "0"), ("BATCH", "101"), ("BLOCK_MS", "99"), ("BLOCK_MS", "5000"), ("CLAIM_MIN_IDLE_MS", "10"),
                     ("MAX_DELIVERIES", "0"), ("DRAIN_SECONDS", "0"), ("DRAIN_SECONDS", "500"), ("HEALTH_PORT", "70000"),
                     ("METRICS_PORT", "0"), ("BATCH", "abc"), ("NAME", "n" * 81), ("DRAIN_SECONDS", "nan")):
        with pytest.raises(ConfigError):
            WorkerConfig.from_env({f"AURORA_EVENT_CONSUMER_{key}": bad})


# ------------------------------------------------------------------------------------------------------------ startup
def test_startup_fails_closed_when_redis_is_unreachable_and_retries_are_bounded(env):
    client, ids, h, Session = env
    r, sleeps = FakeStreamRedis(), []
    r.ping = lambda: (_ for _ in ()).throw(ConnectionError("down"))
    svc = ConsumerService(config(), r, Session, sleep=sleeps.append)
    with pytest.raises(StartupError) as exc:
        svc.startup()
    assert exc.value.code == EXIT_REDIS == 3 and exc.value.dependency == "redis" and len(sleeps) == 2     # retries-1 waits


def test_startup_fails_closed_when_the_database_is_unreachable(env):
    client, ids, h, Session = env

    def broken():
        raise ConnectionError("db down")
    svc = ConsumerService(config(), FakeStreamRedis(), broken, sleep=lambda s: None)
    with pytest.raises(StartupError) as exc:
        svc.startup()
    assert exc.value.code == EXIT_DB == 4 and exc.value.dependency == "database"


def test_startup_succeeds_creates_the_group_and_recovers_after_a_transient_redis_outage(env):
    client, ids, h, Session = env
    r, attempts = FakeStreamRedis(), []
    real_ping = r.ping

    def flaky():
        attempts.append(1)
        if len(attempts) < 3:
            raise ConnectionError("not yet")
        return real_ping()
    r.ping = flaky
    svc = ConsumerService(config(startup_retries=5), r, Session, sleep=lambda s: None)
    svc.startup()
    assert len(attempts) == 3 and (STREAM, GROUP) in r.groups and svc.check_group()


# ------------------------------------------------------------------------------------------------------------- health
def _get(port, path):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_health_endpoints_report_liveness_and_readiness_checks(env):
    client, ids, h, Session = env
    r = FakeStreamRedis()
    svc = ConsumerService(config(), r, Session, heartbeat=lambda *a, **k: None)
    svc.startup()
    svc.start()
    try:
        port = svc.health_port
        assert port > 0
        assert _get(port, "/health") == (200, {"status": "ok"})
        code, body = _get(port, "/health/ready")
        assert code == 200 and body == {"status": "ready", "checks": {"database": True, "redis": True, "group": True, "loop": True}}
        assert _get(port, "/nope")[0] == 404
        real_ping = r.ping
        r.ping = lambda: (_ for _ in ()).throw(ConnectionError("secret-host:6379"))
        code, body = _get(port, "/health/ready")
        assert code == 503 and body["checks"]["redis"] is False and body["checks"]["group"] is False
        assert "secret-host" not in json.dumps(body)                       # check names only, never error text
        r.ping = real_ping
        assert _get(port, "/health/ready")[0] == 200
        svc._last_ok -= 3600                                               # the loop has not succeeded for an hour
        code, body = _get(port, "/health/ready")
        assert code == 503 and body["checks"]["loop"] is False
    finally:
        assert svc.stop_and_drain() == EXIT_OK
    assert svc.liveness() is False


# ---------------------------------------------------------------------------------------------- shutdown and drain
class Gate:
    """A handler that blocks inside its transaction until released (an in-flight message)."""

    def __init__(self):
        self.entered, self.release, self.calls = threading.Event(), threading.Event(), []

    def __call__(self, db, envelope):
        self.calls.append(envelope.event_id)
        self.entered.set()
        assert self.release.wait(10)


def test_graceful_stop_finishes_the_in_flight_message_and_leaves_unstarted_ones_pending(env):
    client, ids, h, Session = env
    r, gate = FakeStreamRedis(), Gate()
    publish_task(Session, r, ids["a"], aggregate_id=1)
    publish_task(Session, r, ids["a"], aggregate_id=2)
    svc = ConsumerService(config(), r, Session, handlers={TASK_TYPE: gate}, heartbeat=lambda *a, **k: None)
    svc.startup()
    svc.start()
    assert gate.entered.wait(10)
    svc.request_stop()                                                      # SIGTERM while message 1 is inside its transaction
    time.sleep(0.2)                                                         # (SQLite shares one connection: no isolation check here)
    gate.release.set()
    assert svc.stop_and_drain() == EXIT_OK
    assert len(gate.calls) == 1 and len(inbox(Session)) == 1                # message 1 committed with its inbox row
    assert len(r.pending(STREAM, GROUP)) == 1                              # message 2 was never started: pending, not lost
    other = EventConsumer(r, Session, name=CONSUMER_NAME, handlers={TASK_TYPE: lambda db, e: None}, consumer_id="c2",
                          claim_min_idle_ms=0)
    assert other.run_once() == {"processed": 1} and r.pending(STREAM, GROUP) == []


def test_drain_is_bounded_and_an_unfinished_message_is_not_acknowledged(env):
    client, ids, h, Session = env
    r, gate = FakeStreamRedis(), Gate()
    publish_task(Session, r, ids["a"])
    svc = ConsumerService(config(drain_seconds=0.3), r, Session, handlers={TASK_TYPE: gate}, heartbeat=lambda *a, **k: None)
    svc.startup()
    svc.start()
    assert gate.entered.wait(10)
    started = time.monotonic()
    assert svc.stop_and_drain() == EXIT_DRAIN == 5
    assert time.monotonic() - started < 3
    assert len(r.pending(STREAM, GROUP)) == 1                               # unacknowledged: redelivered (and deduplicated) later
    gate.release.set()
    svc._thread.join(10)


# ------------------------------------------------------------------------------------- XAUTOCLAIM cursor + metrics
def test_autoclaim_cursor_iterates_with_next_id_and_restarts_at_the_end(env):
    client, ids, h, Session = env
    r, seen = FakeStreamRedis(), []
    for i in range(1, 6):
        publish_task(Session, r, ids["a"], aggregate_id=i)
    r.xgroup_create(STREAM, GROUP)
    r.xreadgroup(GROUP, "dead-consumer", {STREAM: ">"}, count=10)           # a consumer that died holding all five entries
    assert len(r.pending(STREAM, GROUP)) == 5
    c = EventConsumer(r, Session, name="cursor-test", stream=STREAM, claim_min_idle_ms=0, consumer_id="rescuer",
                      handlers={TASK_TYPE: lambda db, e: seen.append(e.aggregate_id)})
    assert [c.run_once(count=2) for _ in range(4)] == [{"processed": 2}, {"processed": 2}, {"processed": 1}, {}]
    assert r.autoclaim_calls == ["0-0", "3-0", "5-0", "0-0"]                  # next_id is followed, then the scan restarts
    assert sorted(seen) == ["1", "2", "3", "4", "5"] and r.pending(STREAM, GROUP) == []


def test_gap_path_reads_the_delivery_count_once_and_counts_the_gap(env):
    client, ids, h, Session = env
    r = FakeStreamRedis()
    publish_task(Session, r, ids["a"], seq=1)
    publish_task(Session, r, ids["a"], op="completed", seq=2)               # same aggregate: aggregate_seq 1 then 2
    del r.streams[STREAM][0]                                                # version 1 was trimmed: consumer sees version 2 first
    c = EventConsumer(r, Session, name="gap-test", stream=STREAM, claim_min_idle_ms=0, consumer_id="g1",
                      handlers={"aurora.task.completed.v1": lambda db, e: None})
    calls = []
    original = c._deliveries
    c._deliveries = lambda msg_id: calls.append(msg_id) or original(msg_id)
    before = sample("aurora_event_consumer_results_total", consumer="gap-test", result="gap")
    assert c.run_once() == {"gap": 1}
    assert len(calls) == 1
    assert sample("aurora_event_consumer_results_total", consumer="gap-test", result="gap") == before + 1


def test_gauges_duration_and_redelivery_metrics(env, monkeypatch):
    client, ids, h, Session = env
    r = FakeStreamRedis()
    publish_task(Session, r, ids["a"])
    fail = {"on": True}

    def handler(db, e):
        if fail["on"]:
            raise RuntimeError("boom")
    c = EventConsumer(r, Session, name="metrics-test", stream=STREAM, claim_min_idle_ms=0, consumer_id="m1",
                      handlers={TASK_TYPE: handler})
    count0 = sample("aurora_event_consumer_processing_seconds_count", consumer="metrics-test")
    redelivered0 = sample("aurora_event_consumer_redeliveries_total", consumer="metrics-test")   # process-wide counter
    assert c.run_once() == {"failed": 1}                                    # first delivery fails: stays pending
    monkeypatch.setattr(time, "time", lambda: 1_000_010.0)
    r.xpending = lambda stream, group: {"pending": 1, "min": "1000000000-0", "max": "1000000000-0", "consumers": []}
    c.refresh_gauges()
    assert sample("aurora_event_consumer_pending_messages", consumer="metrics-test") == 1
    assert sample("aurora_event_consumer_oldest_pending_age_seconds", consumer="metrics-test") == 10.0
    assert sample("aurora_event_consumer_lag_messages", consumer="metrics-test") == 0
    assert sample("aurora_event_poison_stream_length", consumer="metrics-test") == 0
    monkeypatch.undo()
    del r.xpending
    fail["on"] = False
    assert c.run_once() == {"processed": 1}                                 # redelivery succeeds
    assert sample("aurora_event_consumer_redeliveries_total", consumer="metrics-test") == redelivered0 + 1
    assert sample("aurora_event_consumer_processing_seconds_count", consumer="metrics-test") == count0 + 2
    c.refresh_gauges()
    assert sample("aurora_event_consumer_pending_messages", consumer="metrics-test") == 0
    assert sample("aurora_event_consumer_oldest_pending_age_seconds", consumer="metrics-test") == 0


def test_gauge_refresh_never_raises_when_redis_fails(env):
    client, ids, h, Session = env
    r = FakeStreamRedis()
    c = EventConsumer(r, Session, name="gauge-fail", stream=STREAM, handlers={})
    r.xpending = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("down"))
    c.refresh_gauges()


# ------------------------------------------------------------------------------------------------- the real handler
def test_approval_requested_creates_one_notification_per_active_owner_or_admin_only_in_its_tenant(env):
    client, ids, h, Session = env
    r = FakeStreamRedis()
    request_approval(client, h, ids["a"], "key-0000000a")
    assert relay(Session, r) >= 1
    assert HANDLERS.keys() == {APPROVAL_REQUESTED}
    c = EventConsumer(r, Session, name=CONSUMER_NAME, handlers=HANDLERS, stream=STREAM, claim_min_idle_ms=0)
    assert c.run_once()["processed"] == 1
    rows = notifications(Session)
    with Session() as db:
        admins = {m.user_id for m in db.query(Membership).filter(Membership.company_id == ids["a"], Membership.role.in_(["owner", "admin"]))}
    assert {n.user_id for n in rows} == admins and len(rows) == 2 == len(admins)
    assert {n.company_id for n in rows} == {ids["a"]} and notifications(Session, ids["b"]) == []
    assert all(n.title and "deploy.release" in n.body for n in rows)
    (_, fields), = r.entries(STREAM)
    r.xadd(STREAM, fields)                                                   # duplicate delivery of the same event
    r.xadd(STREAM, fields)
    assert c.run_once() == {"duplicate": 2} and len(notifications(Session)) == 2
    assert len(inbox(Session)) == 1


def test_suspended_admins_are_not_notified_and_other_event_types_are_skipped(env):
    client, ids, h, Session = env
    r = FakeStreamRedis()
    request_approval(client, h, ids["a"], "key-0000000c")
    with Session() as db:                                                    # the admin is suspended after the request, before delivery
        m = db.query(Membership).filter_by(company_id=ids["a"], role="admin").one()
        m.status = "suspended"
        suspended = m.user_id
        db.commit()
    publish_task(Session, r, ids["a"])                                       # a task event: no handler registered -> skipped
    relay(Session, r)
    c = EventConsumer(r, Session, name=CONSUMER_NAME, handlers=HANDLERS, stream=STREAM, claim_min_idle_ms=0)
    out = c.run_once()
    assert out.get("processed") == 1 and out.get("skipped") == 1
    rows = notifications(Session)
    assert len(rows) == 1 and rows[0].user_id != suspended


def test_kill_and_restart_recovery_reclaims_pending_without_duplicating_notifications(env):
    client, ids, h, Session = env
    r = FakeStreamRedis()
    request_approval(client, h, ids["a"], "key-0000000d")
    relay(Session, r)

    class Crash(BaseException):
        """The process dies right after the commit, before the XACK."""

    first = EventConsumer(r, Session, name=CONSUMER_NAME, handlers=HANDLERS, stream=STREAM, claim_min_idle_ms=0, consumer_id="dead")
    first._ack = lambda msg_id: (_ for _ in ()).throw(Crash())
    with pytest.raises(Crash):
        first.run_once()
    assert len(r.pending(STREAM, GROUP)) == 1 and len(notifications(Session)) == 2        # committed, never acknowledged
    second = EventConsumer(r, Session, name=CONSUMER_NAME, handlers=HANDLERS, stream=STREAM, claim_min_idle_ms=0, consumer_id="survivor")
    assert second.run_once() == {"duplicate": 1}                                          # re-claimed by ANOTHER consumer id
    assert r.pending(STREAM, GROUP) == [] and len(notifications(Session)) == 2           # no duplicate notification


def test_kill_mid_handler_rolls_back_then_the_survivor_processes_exactly_once(env):
    client, ids, h, Session = env
    r = FakeStreamRedis()
    request_approval(client, h, ids["a"], "key-0000000e")
    relay(Session, r)

    def writes_then_dies(db, envelope):
        HANDLERS[APPROVAL_REQUESTED](db, envelope)
        db.flush()
        raise RuntimeError("process killed after the rows were written")

    first = EventConsumer(r, Session, name=CONSUMER_NAME, handlers={APPROVAL_REQUESTED: writes_then_dies}, stream=STREAM,
                          claim_min_idle_ms=0, consumer_id="dead")
    assert first.run_once() == {"failed": 1}
    assert notifications(Session) == [] and inbox(Session) == [] and len(r.pending(STREAM, GROUP)) == 1   # rolled back as one
    second = EventConsumer(r, Session, name=CONSUMER_NAME, handlers=HANDLERS, stream=STREAM, claim_min_idle_ms=0, consumer_id="survivor")
    assert second.run_once() == {"processed": 1}
    assert len(notifications(Session)) == 2 and r.pending(STREAM, GROUP) == []


def test_notifications_are_in_the_strict_rls_protected_list():
    assert "notifications" in RLS_PROTECTED_TABLES


def test_notification_routes_still_work_for_members_under_tenant_scope(env):
    client, ids, h, Session = env
    r = FakeStreamRedis()
    request_approval(client, h, ids["a"], "key-0000000f")
    relay(Session, r)
    EventConsumer(r, Session, name=CONSUMER_NAME, handlers=HANDLERS, stream=STREAM, claim_min_idle_ms=0).run_once()
    got = client.get(f"/api/companies/{ids['a']}/notifications", headers=h["admin_a"])
    assert got.status_code == 200 and got.json()["total"] == 1
    item = got.json()["items"][0]
    assert client.get(f"/api/companies/{ids['a']}/notifications", headers=h["viewer_a"]).json()["total"] == 0
    assert client.get(f"/api/companies/{ids['b']}/notifications", headers=h["admin_a"]).status_code == 404   # not a member of B
    assert client.post(f"/api/companies/{ids['a']}/notifications/{item['id']}/read", headers=h["admin_a"]).json()["is_read"] is True


# ------------------------------------------------------------------------------------------- PostgreSQL (runtime role)
def _approval_envelope(event_id, org, approval_id="ap-1"):
    payload = {"id": approval_id, "organization_id": org, "operation": "deploy.release", "status": "pending"}
    return {"event_id": event_id, "event_type": APPROVAL_REQUESTED, "organization_id": str(org), "aggregate_type": "approval",
            "aggregate_id": approval_id, "correlation_id": "", "payload": json.dumps(payload), "schema_version": "1",
            "occurred_at": "2026-01-01T00:00:00+00:00", "producer": "aurora-backend", "aggregate_seq": "1"}


def _seed_members(s, a, b):
    q(s, "INSERT INTO users (email, full_name, password_hash, is_active, token_version, mfa_enabled, created_at) VALUES "
         "('adm@t.local','adm','x',true,0,false,now()), ('view@t.local','view','x',true,0,false,now()), ('b@t.local','b','x',true,0,false,now())")
    uid = {e: i for i, e in q(s, "SELECT id, email FROM users")}
    for email, org, role in (("u@t.local", a, "owner"), ("adm@t.local", a, "admin"), ("view@t.local", a, "viewer"), ("b@t.local", b, "owner")):
        q(s, "INSERT INTO memberships (user_id, company_id, role, status) VALUES (:u, :c, :r, 'active')", u=uid[email], c=org, r=role)
    return uid


def test_postgres_notifications_force_rls_is_strict_isolated_and_reversible(app_db):  # noqa: F811
    s, eng, a, b, user = app_db
    ins = "INSERT INTO notifications (company_id, user_id, title, body, is_read, created_at) VALUES (:o, :u, 't', 'b', false, now())"
    assert q(s, "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'notifications'") == [(True, True)]
    pol, = q(s, "SELECT qual, with_check FROM pg_policies WHERE tablename = 'notifications' AND policyname = 'tenant_isolation'")
    assert all("rls_system" in e and "current_org_id" in e and " IS NULL" not in e for e in pol)
    with eng.begin() as c:
        scoped(c, a)
        c.execute(text(ins), {"o": a, "u": user})
    with eng.begin() as c:
        scoped(c, b)
        assert c.execute(text("SELECT count(*) FROM notifications")).scalar() == 0               # tenant B cannot see A's rows
        with pytest.raises(DBAPIError, match="row-level security"):
            c.execute(text(ins), {"o": a, "u": user})                                            # nor write into A
    with eng.begin() as c:                                                                       # unscoped: nothing, no writes
        assert c.execute(text("SELECT count(*) FROM notifications")).scalar() == 0
        assert c.execute(text("UPDATE notifications SET is_read = true")).rowcount == 0
    with eng.begin() as c:
        c.execute(text("SELECT set_config('app.rls_system', 'on', true)"))                       # the overdue sweep's scope still works
        assert c.execute(text("SELECT count(*) FROM notifications")).scalar() == 1
    alembic(s, "downgrade", "0050_event_inbox")                                                  # exactly what 0051 added is removed
    assert q(s, "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'notifications'") == [(False, False)]
    assert q(s, "SELECT count(*) FROM pg_policies WHERE tablename = 'notifications'")[0][0] == 0
    alembic(s, "upgrade", "head")
    alembic(s, "upgrade", "head")                                                                # idempotent
    assert q(s, "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'notifications'") == [(True, True)]
    assert q(s, "SELECT count(*) FROM notifications")[0][0] == 1                                 # data survived the round trip


def test_postgres_handler_is_transactionally_idempotent_under_the_runtime_role(app_db):  # noqa: F811
    s, eng, a, b, user = app_db
    uid = _seed_members(s, a, b)
    ev = str(uuid.uuid4())
    q(s, "INSERT INTO outbox_events (id, organization_id, event_type, aggregate_type, aggregate_id, payload, correlation_id, created_at, aggregate_seq) "
         "VALUES (:id, :o, :t, 'approval', 'ap-1', :p, '', now(), 1)", id=ev, o=a, t=APPROVAL_REQUESTED,
      p=_approval_envelope(ev, a)["payload"])
    Session = sessionmaker(bind=eng, expire_on_commit=False)
    r = FakeStreamRedis()
    r.xadd(STREAM, _approval_envelope(ev, a))

    def dies_after_writing(db, envelope):
        HANDLERS[APPROVAL_REQUESTED](db, envelope)
        db.flush()
        assert db.execute(text("SELECT count(*) FROM notifications")).scalar() == 2           # visible inside the transaction only
        raise RuntimeError("killed")
    first = EventConsumer(r, Session, name=CONSUMER_NAME, stream=STREAM, claim_min_idle_ms=0, consumer_id="dead",
                          handlers={APPROVAL_REQUESTED: dies_after_writing})
    assert first.run_once() == {"failed": 1}
    assert q(s, "SELECT count(*) FROM notifications")[0][0] == 0                              # notification + inbox rolled back together
    assert q(s, "SELECT count(*) FROM processed_events")[0][0] == 0
    survivor = EventConsumer(r, Session, name=CONSUMER_NAME, stream=STREAM, claim_min_idle_ms=0, consumer_id="survivor", handlers=HANDLERS)
    assert survivor.run_once() == {"processed": 1}
    rows = q(s, "SELECT company_id, user_id FROM notifications ORDER BY user_id")
    assert rows == sorted((a, uid[e]) for e in ("u@t.local", "adm@t.local"))                  # owner + admin of A; viewer and B untouched
    r.xadd(STREAM, _approval_envelope(ev, a))                                                  # redelivery after commit
    r.xadd(STREAM, _approval_envelope(ev, a))
    assert survivor.run_once() == {"duplicate": 2}
    assert q(s, "SELECT count(*) FROM notifications")[0][0] == 2
    assert q(s, "SELECT consumer_name, organization_id FROM processed_events") == [(CONSUMER_NAME, a)]
    assert r.pending(STREAM, GROUP) == []


# ---- startup RLS check (Phase 7: false AuroraRlsCheckNotOk from the consumer's default gauge) ------------------------
def _rls_gauge() -> float:
    return REGISTRY.get_sample_value("aurora_rls_check_ok")


def test_check_rls_sets_the_gauge_when_the_role_is_safe(monkeypatch):
    import app.enterprise_core as core
    import app.event_consumer_worker as ecw
    monkeypatch.setattr(core, "rls_role_problems", lambda conn: [])
    monkeypatch.setattr(core, "rls_policy_problems", lambda conn: [])

    class _Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class _Engine:
        def connect(self): return _Conn()
    assert ecw.check_rls(_Engine(), "production") is True
    assert _rls_gauge() == 1


def test_check_rls_fails_closed_in_strict_environments(monkeypatch):
    import app.enterprise_core as core
    import app.event_consumer_worker as ecw
    monkeypatch.setattr(core, "rls_role_problems", lambda conn: ["bypassrls:aurora_app"])
    monkeypatch.setattr(core, "rls_policy_problems", lambda conn: [])

    class _Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class _Engine:
        def connect(self): return _Conn()
    assert ecw.check_rls(_Engine(), "production") is False      # main() then exits EXIT_RLS
    assert _rls_gauge() == 0
    assert ecw.check_rls(_Engine(), "development") is True      # relaxed environments only warn
    assert ecw.EXIT_RLS == 6


def test_check_rls_fails_closed_when_the_database_is_unreachable():
    import app.event_consumer_worker as ecw

    class _Engine:
        def connect(self): raise OSError("db down")
    assert ecw.check_rls(_Engine(), "production") is False
    assert REGISTRY.get_sample_value("aurora_rls_check_problems", {"problem": "check_failed"}) == 1
