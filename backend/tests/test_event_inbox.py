"""Idempotent, tenant-safe event consumption (Phase 6 increment 3): duplicate delivery runs the handler once (Scenario C), forged or
malformed envelopes are never processed, handler runs in the envelope tenant's scope, redelivery and max-deliveries behave.
SQLite + an in-memory stream; no network. (PostgreSQL RLS / trigger behaviour: test_event_inbox_pg.py.)"""
import json

import pytest
from sqlalchemy import select

from app.enterprise_core import relay_outbox_events_once
from app.event_consumer import EventConsumer
from app.metrics import EVENT_CONSUMER_RESULTS
from app.models import ProcessedEvent
from tests.event_helpers import FakeStreamRedis, make_event
from tests.test_enterprise_core import env  # noqa: F401  (fixture; the PostgreSQL parameter is deselected by -k "not postgres")

STREAM = "aurora:events"
POISON = "aurora:events:poison"
TYPE = "aurora.task.started.v1"


class Recorder:
    def __init__(self, fail_times=0):
        self.calls, self.fail_times = [], fail_times

    def __call__(self, db, envelope):
        self.calls.append({"event_id": envelope.event_id, "org": envelope.organization_id,
                           "rls_org": db.info.get("rls_org_id"), "system": db.info.get("rls_system")})
        if len(self.calls) <= self.fail_times:
            raise RuntimeError("boom")


def consumer(Session, redis, handler, **kw):
    kw.setdefault("claim_min_idle_ms", 0)
    return EventConsumer(redis, Session, name="test-consumer", handlers={TYPE: handler}, stream=STREAM, **kw)


def publish(Session, redis, org, **kw):
    db = Session()
    row = make_event(db, org, **kw)
    assert relay_outbox_events_once(db, redis) >= 1
    db.close()
    return row


def inbox(Session):
    db = Session()
    rows = db.execute(select(ProcessedEvent)).scalars().all()
    db.close()
    return rows


def test_duplicate_delivery_is_processed_exactly_once(env):                      # Scenario C
    client, ids, h, Session = env
    r, h1 = FakeStreamRedis(), Recorder()
    row = publish(Session, r, ids["a"])
    c = consumer(Session, r, h1)
    assert c.run_once() == {"processed": 1}
    (_, fields), = r.entries(STREAM)
    r.xadd(STREAM, fields)                                                       # the SAME event delivered again (relay retry / redelivery)
    r.xadd(STREAM, fields)
    assert c.run_once() == {"duplicate": 2}
    assert len(h1.calls) == 1 and h1.calls[0]["event_id"] == row.id
    (p,) = inbox(Session)
    assert (p.consumer_name, p.event_id, p.organization_id, p.event_type) == ("test-consumer", row.id, ids["a"], TYPE)
    assert r.pending(STREAM, "aurora-consumers") == []                           # every delivery was acknowledged


def test_two_consumers_with_different_names_each_process_the_event_once(env):
    client, ids, h, Session = env
    r, ha, hb = FakeStreamRedis(), Recorder(), Recorder()
    publish(Session, r, ids["a"])
    consumer(Session, r, ha).run_once()
    other = EventConsumer(r, Session, name="other-consumer", handlers={TYPE: hb}, stream=STREAM, group="other-group")
    other.run_once()
    assert len(ha.calls) == 1 and len(hb.calls) == 1
    assert sorted(p.consumer_name for p in inbox(Session)) == ["other-consumer", "test-consumer"]


def test_handler_runs_in_the_envelope_tenant_scope_never_system_scope(env):
    client, ids, h, Session = env
    r, rec = FakeStreamRedis(), Recorder()
    publish(Session, r, ids["b"])
    consumer(Session, r, rec).run_once()
    assert rec.calls[0]["org"] == ids["b"] and rec.calls[0]["rls_org"] == str(ids["b"]) and not rec.calls[0]["system"]


def test_handler_failure_is_redelivered_and_inbox_row_is_rolled_back_with_the_side_effect(env):
    client, ids, h, Session = env
    r, rec = FakeStreamRedis(), Recorder(fail_times=2)
    publish(Session, r, ids["a"])
    c = consumer(Session, r, rec)
    assert c.run_once() == {"failed": 1} and inbox(Session) == [] and len(r.pending(STREAM, "aurora-consumers")) == 1
    assert c.run_once() == {"failed": 1} and inbox(Session) == []
    assert c.run_once() == {"processed": 1} and len(inbox(Session)) == 1        # the third delivery succeeds
    assert r.pending(STREAM, "aurora-consumers") == [] and len(rec.calls) == 3
    assert c.run_once() == {}


def test_poison_message_is_dead_after_max_deliveries_and_never_loops_forever(env):
    client, ids, h, Session = env
    r, rec = FakeStreamRedis(), Recorder(fail_times=10**6)
    row = publish(Session, r, ids["a"])
    c = consumer(Session, r, rec, max_deliveries=3)
    results = [c.run_once() for _ in range(5)]
    assert results[:3] == [{"failed": 1}] * 3 and results[3] == {"dead": 1} and results[4] == {}
    assert len(rec.calls) == 3 and inbox(Session) == [] and r.pending(STREAM, "aurora-consumers") == []
    (_, rec_fields), = r.entries(POISON)
    assert rec_fields["reason"] == "max_deliveries_exceeded" and rec_fields["event_id"] == row.id
    assert "payload" not in rec_fields                                           # metadata only


def _inject(r, fields):
    r.xadd(STREAM, fields)


def _real_fields(Session, r, org, **kw):
    row = publish(Session, r, org, **kw)
    return dict(r.entries(STREAM)[-1][1]), row


@pytest.mark.parametrize("over,reason", [
    ({"event_id": "123"}, "event_id_not_uuid"), ({"organization_id": ""}, "organization_id_invalid"),
    ({"organization_id": "abc"}, "organization_id_invalid"), ({"organization_id": "999999"}, "organization_mismatch"),
    ({"event_type": "aurora.not.registered.v1"}, "event_type_unregistered"),
    ({"payload": json.dumps({"task_id": 1})}, "payload_missing_required_key"),
])
def test_malformed_or_forged_envelopes_are_rejected_acked_and_never_processed(env, over, reason):
    client, ids, h, Session = env
    r, rec = FakeStreamRedis(), Recorder()
    fields, _ = _real_fields(Session, r, ids["a"])
    r.streams[STREAM].clear()
    r.groups.clear()
    before = EVENT_CONSUMER_RESULTS.labels("test-consumer", "rejected")._value.get()
    _inject(r, {**fields, **over})
    c = consumer(Session, r, rec)
    assert c.run_once() == {"rejected": 1}
    assert rec.calls == [] and inbox(Session) == []
    assert r.pending(STREAM, "aurora-consumers") == []                           # acknowledged: no redelivery loop
    (_, poison), = r.entries(POISON)
    assert poison["reason"] == reason and "payload" not in poison
    assert EVENT_CONSUMER_RESULTS.labels("test-consumer", "rejected")._value.get() == before + 1


def test_unknown_organization_is_rejected(env):
    client, ids, h, Session = env
    r, rec = FakeStreamRedis(), Recorder()
    fields, row = _real_fields(Session, r, ids["a"])
    r.streams[STREAM].clear()
    r.groups.clear()
    payload = json.loads(fields["payload"])
    payload["organization_id"] = 424242
    _inject(r, {**fields, "organization_id": "424242", "payload": json.dumps(payload)})
    assert consumer(Session, r, rec).run_once() == {"rejected": 1}
    assert rec.calls == [] and r.entries(POISON)[0][1]["reason"] == "organization_unknown"


def test_cross_tenant_forgery_cannot_be_processed_under_another_tenant(env):
    """An attacker with stream write access re-labels tenant A's real event (envelope AND payload) as tenant B's. The handler must
    never run: there is no outbox record of tenant B with that id."""
    client, ids, h, Session = env
    r, rec = FakeStreamRedis(), Recorder()
    fields, row = _real_fields(Session, r, ids["a"])
    r.streams[STREAM].clear()
    r.groups.clear()
    payload = json.loads(fields["payload"])
    payload["organization_id"] = ids["b"]
    _inject(r, {**fields, "organization_id": str(ids["b"]), "payload": json.dumps(payload)})
    assert consumer(Session, r, rec).run_once() == {"rejected": 1}
    assert rec.calls == [] and inbox(Session) == []
    assert r.entries(POISON)[0][1]["reason"] == "origin_not_found"
    # the genuine message of tenant A is still processed normally
    _inject(r, fields)
    assert consumer(Session, r, rec).run_once() == {"processed": 1}
    assert rec.calls[0]["org"] == ids["a"]


def test_event_without_a_registered_handler_is_acknowledged_and_skipped(env):
    client, ids, h, Session = env
    r = FakeStreamRedis()
    publish(Session, r, ids["a"], op="completed")
    c = consumer(Session, r, Recorder())
    assert c.run_once() == {"skipped": 1} and inbox(Session) == [] and r.pending(STREAM, "aurora-consumers") == []


def test_only_the_consumer_worker_imports_the_framework_and_the_framework_registers_no_handler():
    """Phase 7: the framework is started by exactly one module (app/event_consumer_worker.py). Nothing else in app/ or the other
    entrypoints imports it, and event_consumer.py itself contains no handler registration."""
    import pathlib
    app_dir = pathlib.Path(__file__).resolve().parents[1]
    users = sorted(p.name for p in list((app_dir / "app").glob("*.py")) + [app_dir / "worker.py", app_dir / "distributed_worker.py"]
                   if "app.event_consumer import" in p.read_text(encoding="utf-8") and p.name != "event_consumer.py")
    assert users == ["event_consumer_worker.py"]
    assert "HANDLERS" not in (app_dir / "app" / "event_consumer.py").read_text(encoding="utf-8")


def _three_in_order(Session, r, org):
    rows = []
    for op in ("started", "completed", "approved"):
        db = Session()
        rows.append(make_event(db, org, aggregate_id=1, op=op).id)
        db.close()
    db = Session()
    assert relay_outbox_events_once(db, r) == 3
    db.close()
    entries = {f["event_id"]: f for _, f in r.entries(STREAM)}
    return rows, entries


def multi_consumer(Session, r, rec, **kw):
    kw.setdefault("claim_min_idle_ms", 0)
    handlers = {f"aurora.task.{op}.v1": rec for op in ("started", "completed", "approved")}
    return EventConsumer(r, Session, name="test-consumer", handlers=handlers, stream=STREAM, **kw)


def test_version_check_holds_a_gap_until_the_missing_version_arrives_then_processes_in_order(env):
    client, ids, h, Session = env
    r, rec = FakeStreamRedis(), Recorder()
    rows, entries = _three_in_order(Session, r, ids["a"])
    r.streams[STREAM].clear()
    r.groups.clear()
    for e in (rows[2], rows[0], rows[1]):                                       # delivered out of order: 3, 1, 2
        r.xadd(STREAM, entries[e])
    c = multi_consumer(Session, r, rec)
    assert c.run_once() == {"gap": 1, "processed": 2}
    assert [x["event_id"] for x in rec.calls] == [rows[0], rows[1]]              # 3 was NOT processed ahead of 1 and 2
    assert len(r.pending(STREAM, "aurora-consumers")) == 1                       # the gap stays pending (not acked)
    assert c.run_once() == {"processed": 1}                                      # redelivered once 1 and 2 are done
    assert [x["event_id"] for x in rec.calls] == rows
    assert r.pending(STREAM, "aurora-consumers") == []


def test_version_check_acks_an_older_version_as_a_duplicate_without_effect(env):
    client, ids, h, Session = env
    r, rec = FakeStreamRedis(), Recorder()
    rows, entries = _three_in_order(Session, r, ids["a"])
    c = multi_consumer(Session, r, rec, verify_origin=False)
    assert c.run_once() == {"processed": 3}
    stale = {**entries[rows[1]], "event_id": "22222222-2222-4222-8222-222222222222"}   # a different event id carrying version 2
    r.xadd(STREAM, stale)
    assert c.run_once() == {"duplicate": 1} and len(rec.calls) == 3 and len(inbox(Session)) == 3


def test_sequence_gap_goes_to_poison_after_max_deliveries_and_does_not_block_other_aggregates(env):
    client, ids, h, Session = env
    r, rec = FakeStreamRedis(), Recorder()
    rows, entries = _three_in_order(Session, r, ids["a"])
    other = publish(Session, r, ids["a"], aggregate_id=2)
    r.streams[STREAM].clear()
    r.groups.clear()
    r.xadd(STREAM, entries[rows[1]])                                             # version 2 arrives, version 1 never does
    c = multi_consumer(Session, r, rec, max_deliveries=3)
    assert c.run_once() == {"gap": 1}
    r.xadd(STREAM, {**entries[rows[0]], "aggregate_type": "task", "aggregate_id": "2", "event_id": other.id,
                    "payload": other.payload, "aggregate_seq": "1"})             # another aggregate is not blocked by the gap
    assert c.run_once() == {"gap": 1, "processed": 1}
    assert c.run_once() == {"dead": 1}
    (_, p), = r.entries(POISON)
    assert p["reason"] == "sequence_gap" and p["event_id"] == rows[1] and "payload" not in p
    assert [x["event_id"] for x in rec.calls] == [other.id] and r.pending(STREAM, "aurora-consumers") == []


def test_redelivery_after_a_crash_between_commit_and_xack_runs_the_handler_once(env):
    client, ids, h, Session = env
    r, rec = FakeStreamRedis(), Recorder()
    publish(Session, r, ids["a"])
    c = consumer(Session, r, rec)
    real_ack, boom = c._ack, {"n": 0}

    def crashing_ack(msg_id):
        boom["n"] += 1
        raise RuntimeError("worker died before XACK")
    c._ack = crashing_ack
    with pytest.raises(RuntimeError):
        c.run_once()
    assert len(rec.calls) == 1 and len(inbox(Session)) == 1                      # the side effect and the inbox row are committed
    assert len(r.pending(STREAM, "aurora-consumers")) == 1                       # but the message was never acknowledged
    c._ack = real_ack
    assert c.run_once() == {"duplicate": 1}                                      # redelivery: inbox hit, handler NOT executed again
    assert len(rec.calls) == 1 and r.pending(STREAM, "aurora-consumers") == []
