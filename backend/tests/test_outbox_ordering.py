"""Per-aggregate ordering in the outbox relay (Phase 6 increment 3).

SQLite: a dead-lettered event HOLDS the later events of its aggregate (not skipped, counted, visible) while other aggregates go on;
a requeue releases them in order. PostgreSQL (`postgres` in the name): the commit-order rule - same-aggregate enqueues are serialised by a
transaction-scoped advisory lock, so a later-seq row cannot commit before an earlier one of its aggregate.
"""
import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.enterprise_core import RELAY_MAX_ATTEMPTS, outbox_backlog_stats, relay_outbox_events_once
from app.metrics import OUTBOX_DEAD_LETTERED, OUTBOX_HELD
from app.models import Company, OutboxEvent
from tests.event_helpers import FakeStreamRedis, make_event
from tests.test_enterprise_core import env  # noqa: F401  (fixture; the PostgreSQL parameter is deselected by -k "not postgres")


class SelectivePoison(FakeStreamRedis):
    def __init__(self, poison_ids):
        super().__init__()
        self.poison = set(poison_ids)

    def xadd(self, stream, fields, **kw):
        if fields.get("event_id") in self.poison:
            raise ValueError("bad event")
        return super().xadd(stream, fields, **kw)


def _ids(r):
    return [f["event_id"] for _, f in r.entries("aurora:events")]


def test_dead_letter_holds_later_events_of_the_same_aggregate_only(env):
    client, ids, h, Session = env
    db = Session()
    org = ids["a"]
    e1 = make_event(db, org, aggregate_id=10, op="started", seq=1).id
    e2 = make_event(db, org, aggregate_id=10, op="completed", seq=2).id
    e3 = make_event(db, org, aggregate_id=10, op="approved", seq=3).id
    o1 = make_event(db, org, aggregate_id=20, op="started", seq=1).id           # another aggregate
    o2 = make_event(db, ids["b"], aggregate_id=10, op="started", seq=1).id      # same aggregate id, another TENANT
    r = SelectivePoison([e1])
    for _ in range(RELAY_MAX_ATTEMPTS - 1):
        with pytest.raises(ValueError):
            relay_outbox_events_once(db, r)
        assert r.entries("aurora:events") == []                                   # order preserved while retries remain
    assert relay_outbox_events_once(db, r) == 2                                   # e1 dead-lettered in this batch
    assert _ids(r) == [o1, o2]                                                    # e2 and e3 were NOT published ahead of e1
    row = db.get(OutboxEvent, e1)
    db.refresh(row)
    assert row.dead_lettered_at is not None and row.published_at is None
    assert outbox_backlog_stats(db) == {"dead_lettered": 1, "held": 2}
    assert OUTBOX_DEAD_LETTERED._value.get() == 1 and OUTBOX_HELD._value.get() == 2
    assert relay_outbox_events_once(db, r) == 0                                   # still held on the next pass (not skipped)
    for e in (e2, e3):
        db.expire_all()
        assert db.get(OutboxEvent, e).published_at is None and db.get(OutboxEvent, e).dead_lettered_at is None
    # a requeue (what the platform endpoint does) releases the aggregate, in order
    db.execute(update(OutboxEvent).where(OutboxEvent.id == e1).values(dead_lettered_at=None, attempts=0, last_error=None))
    db.commit()
    clean = FakeStreamRedis()
    assert relay_outbox_events_once(db, clean) == 3
    assert _ids(clean) == [e1, e2, e3]
    assert outbox_backlog_stats(db) == {"dead_lettered": 0, "held": 0}
    db.close()


def test_dead_letter_in_the_middle_holds_only_what_comes_after_it(env):
    client, ids, h, Session = env
    db = Session()
    org = ids["a"]
    first = make_event(db, org, aggregate_id=7, op="started", seq=1).id
    middle = make_event(db, org, aggregate_id=7, op="completed", seq=2).id
    last = make_event(db, org, aggregate_id=7, op="approved", seq=3).id
    r = SelectivePoison([middle])
    for _ in range(RELAY_MAX_ATTEMPTS - 1):
        with pytest.raises(ValueError):
            relay_outbox_events_once(db, r)
    assert _ids(r) == [first]                                                     # the head was published by the first pass
    assert relay_outbox_events_once(db, r) == 0                                   # 5th failure of `middle`: dead-lettered, `last` held
    assert _ids(r) == [first] and last not in _ids(r) and middle not in _ids(r)
    assert outbox_backlog_stats(db) == {"dead_lettered": 1, "held": 1}
    db.close()


# ------------------------------------------------------------------------------------------------------ PostgreSQL
@pytest.fixture
def pg(pg_engine):
    """Migrated scratch database; every session opened through `open_session` is closed before the next test truncates."""
    sessions = []
    maker = sessionmaker(bind=pg_engine, expire_on_commit=False, autoflush=False)

    def open_session():
        s = maker()
        sessions.append(s)
        return s

    boot = open_session()
    boot.add(Company(name="A"))
    boot.commit()
    org = boot.scalar(select(Company.id))
    boot.close()
    try:
        yield open_session, org
    finally:
        for s in sessions:
            s.rollback()
            s.close()


def _blocked(session, org, **kw):
    """True when this enqueue could not take the aggregate lock within 300 ms (another open transaction holds it)."""
    session.execute(text("SET LOCAL lock_timeout = '300ms'"))
    try:
        make_event(session, org, commit=False, **kw)
        return False
    except OperationalError:
        session.rollback()
        return True


def test_postgres_same_aggregate_enqueues_are_serialised_until_commit_so_seq_order_is_commit_order(pg):
    """T1 enqueues for an aggregate and stays open. A second transaction cannot draw a (later) seq for the SAME aggregate until T1
    ends, so the later-seq row can never commit first. The relay therefore publishes [earlier, later] in seq order."""
    open_session, org = pg
    t1, t2 = open_session(), open_session()
    early = make_event(t1, org, aggregate_id=5, op="started", seq=1, commit=False)
    assert _blocked(t2, org, aggregate_id=5, op="completed", seq=2)                       # same aggregate: waits for T1
    assert not _blocked(t2, org, aggregate_id=6, op="started", seq=1)                     # another aggregate: not blocked
    t2.commit()
    other = t2.scalar(select(OutboxEvent.id).where(OutboxEvent.aggregate_id == "6"))
    relay_db, r = open_session(), FakeStreamRedis()
    assert relay_outbox_events_once(relay_db, r) == 1 and _ids(r) == [other]               # T1 uncommitted: its aggregate has nothing to publish
    t1.commit()
    late = make_event(t2, org, aggregate_id=5, op="completed", seq=2)                       # now it can draw its seq
    assert late.seq > early.seq
    assert relay_outbox_events_once(relay_db, r) == 2
    assert _ids(r)[1:] == [early.id, late.id]


def test_postgres_rolled_back_transaction_releases_the_aggregate(pg):
    open_session, org = pg
    t1, t2 = open_session(), open_session()
    make_event(t1, org, aggregate_id=9, op="started", seq=1, commit=False)
    assert _blocked(t2, org, aggregate_id=9, op="completed", seq=2)
    t1.rollback()
    kept = make_event(t2, org, aggregate_id=9, op="completed", seq=2)
    relay_db, r = open_session(), FakeStreamRedis()
    assert relay_outbox_events_once(relay_db, r) == 1 and _ids(r) == [kept.id]


def test_postgres_unrelated_committed_rows_publish_in_order(pg):
    open_session, org = pg
    s = open_session()
    a = make_event(s, org, aggregate_id=1).id
    b = make_event(s, org, aggregate_id=2).id
    relay_db, r = open_session(), FakeStreamRedis()
    assert relay_outbox_events_once(relay_db, r) == 2 and _ids(r) == [a, b]


def test_postgres_aggregate_seq_is_gapless_under_concurrent_writers_and_the_unique_backstop_rejects_a_duplicate(pg, pg_engine):
    import threading
    from sqlalchemy.exc import IntegrityError
    open_session, org = pg
    errors = []

    def writer():
        s = open_session()
        try:
            for _ in range(5):
                make_event(s, org, aggregate_id=77, op="started")                    # each in its own transaction
        except Exception as exc:                                                     # noqa: BLE001
            errors.append(exc)
        finally:
            s.close()

    threads = [threading.Thread(target=writer) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(120) for t in threads]
    assert not errors, errors
    s = open_session()
    rows = s.execute(select(OutboxEvent.seq, OutboxEvent.aggregate_seq).where(OutboxEvent.aggregate_id == "77")
                     .order_by(OutboxEvent.seq)).all()
    assert [a for _, a in rows] == list(range(1, 11))                                # seq order == version order == commit order
    dup = OutboxEvent(id="11111111-1111-4111-8111-111111111111", organization_id=org, event_type="aurora.task.started.v1",
                      aggregate_type="task", aggregate_id="77", payload="{}", aggregate_seq=4)
    s.add(dup)
    with pytest.raises(IntegrityError):                                              # the lock bypassed: the version still cannot repeat
        s.flush()
    s.rollback()


def test_postgres_a_session_that_dies_or_rolls_back_while_holding_the_lock_does_not_block_the_next_writer(pg, pg_engine):
    open_session, org = pg
    killed = open_session()
    make_event(killed, org, aggregate_id=31, op="started", commit=False)
    pid = killed.execute(text("SELECT pg_backend_pid()")).scalar()
    waiter = open_session()
    assert _blocked(waiter, org, aggregate_id=31, op="completed")                    # held while the writer is alive
    with pg_engine.connect() as c:                                                   # the worker dies: connection terminated
        c.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})
        c.commit()
    import time
    time.sleep(0.5)
    nxt = make_event(waiter, org, aggregate_id=31, op="completed")                  # PostgreSQL released the lock: not blocked
    assert nxt.aggregate_seq == 1                                                    # the dead transaction never existed
    try:
        killed.rollback()
    except Exception:                                                                # noqa: BLE001 - connection is gone
        pass
    rolled = open_session()
    make_event(rolled, org, aggregate_id=32, op="started", commit=False)
    other = open_session()
    assert _blocked(other, org, aggregate_id=32, op="completed")
    rolled.rollback()                                                                # rollback releases it too
    assert make_event(other, org, aggregate_id=32, op="completed").aggregate_seq == 1
