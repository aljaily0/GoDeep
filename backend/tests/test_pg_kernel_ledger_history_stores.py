"""PgDecisionLedgerStore / PgWorkflowHistoryStore (kernel_consumed_decisions, workflow_history_events,
workflow_activity_results). SQLite + PostgreSQL (conftest pg_engine); the RLS test needs the NOSUPERUSER role (PostgreSQL)."""
import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from aurora.workflow import HistoryConflict, make_event, verify_history
from app.db import Base
from app.kernel_stores import KernelStores, PgDecisionLedgerStore, PgWorkflowHistoryStore, metadata as kernel_metadata
from tests.test_persistence_increment4 import _make_app_role

KEY = b"k" * 32

def _now():
    return datetime.now(timezone.utc)


NOW = _now()   # expiries below leave hours of margin: PostgreSQL test runs are slow


@pytest.fixture(params=["sqlite", "postgres"])
def db_env(request, tmp_path):
    """-> (new_factory, backend): new_factory() opens a NEW engine on the same database (a 'process restart')."""
    engines = []
    if request.param == "postgres":
        owner = request.getfixturevalue("pg_engine")
        url = owner.url
    else:
        url = f"sqlite:///{tmp_path / 'kernel.db'}"
        boot = create_engine(url)
        Base.metadata.create_all(boot); kernel_metadata.create_all(boot); boot.dispose()

    def new_factory():
        eng = create_engine(url)
        engines.append(eng)
        return sessionmaker(bind=eng, expire_on_commit=False)
    yield new_factory, request.param
    for e in engines:
        e.dispose()


def chain(instance="wf-1", n=3):
    events, prev = [], ""
    for i in range(n):
        e = make_event(KEY, instance, i, "workflow_started" if i == 0 else "activity_scheduled", {"i": i, "z": [1, 2]},
                       f"2026-01-01T00:00:0{i}+00:00", prev)
        events.append(e); prev = e.hash
    return events


# --- decision ledger ----------------------------------------------------------------------------------------------
def test_decision_is_consumed_exactly_once(db_env):
    new, _ = db_env
    ledger = PgDecisionLedgerStore(new())
    exp = NOW + timedelta(hours=1)
    assert ledger.consume("d-1", exp) is True
    assert ledger.consume("d-1", exp) is False
    assert ledger.consume("d-1", None) is False
    assert ledger.consume("d-2", exp) is True
    assert ledger.consume("d-never", None) is True and ledger.consume("d-never", None) is False


def test_expired_malformed_and_empty_decisions_are_refused_and_not_recorded(db_env):
    new, _ = db_env
    f = new()
    ledger = PgDecisionLedgerStore(f)
    for bad in (NOW - timedelta(seconds=1), NOW, datetime.now(), "tomorrow"):
        assert ledger.consume("late", bad) is False
    assert ledger.consume("", NOW + timedelta(hours=1)) is False
    assert ledger.consume(None, NOW + timedelta(hours=1)) is False        # type: ignore[arg-type]
    with f() as s:
        assert s.execute(text("SELECT count(*) FROM kernel_consumed_decisions")).scalar() == 0
    assert ledger.consume("late", NOW + timedelta(hours=1)) is True       # a refused attempt did not burn the id


def test_prune_removes_only_expired_rows_and_expiry_does_not_depend_on_the_row(db_env):
    new, _ = db_env
    ledger = PgDecisionLedgerStore(new())
    short, long_ = NOW + timedelta(hours=2), NOW + timedelta(days=2)
    assert ledger.consume("short", short) and ledger.consume("long", long_) and ledger.consume("forever", None)
    assert ledger.prune(now=NOW) == 0
    assert ledger.prune(now=NOW + timedelta(hours=3)) == 1                 # only "short" has expired at that instant
    assert ledger.consume("long", long_) is False and ledger.consume("forever", None) is False
    assert ledger.prune(now=NOW + timedelta(days=3)) == 1                  # "long"; "forever" is never pruned
    assert ledger.consume("forever", None) is False
    assert ledger.consume("long", NOW - timedelta(days=1)) is False        # pruned row, past expiry: refused by the expiry check


def test_decisions_survive_a_restart(db_env):
    new, _ = db_env
    assert PgDecisionLedgerStore(new()).consume("persist", NOW + timedelta(hours=1)) is True
    assert PgDecisionLedgerStore(new()).consume("persist", NOW + timedelta(hours=1)) is False   # fresh engine + store


def test_concurrent_consumers_race_to_exactly_one_winner(db_env):
    new, backend = db_env
    if backend != "postgres":
        pytest.skip("row-level write concurrency needs PostgreSQL")
    results, stores = [], [PgDecisionLedgerStore(new()) for _ in range(8)]
    barrier = threading.Barrier(len(stores))

    def run(st):
        barrier.wait()
        results.append(st.consume("race", NOW + timedelta(hours=1)))
    threads = [threading.Thread(target=run, args=(s,)) for s in stores]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert results.count(True) == 1 and results.count(False) == len(stores) - 1


# --- workflow history ----------------------------------------------------------------------------------------------
def test_append_read_order_conflicts_and_chain_integrity(db_env):
    new, _ = db_env
    st = PgWorkflowHistoryStore(new(), "7")
    assert st.read("wf-1") == ()
    events = chain()
    for i, e in enumerate(events):
        st.append("wf-1", i, e)
    got = st.read("wf-1")
    assert got == tuple(events) and [e.seq for e in got] == [0, 1, 2]
    assert got[1].data == {"i": 1, "z": [1, 2]}
    verify_history(KEY, "wf-1", got)
    for stale in (0, 1, 2):                                   # lost race: log already longer
        with pytest.raises(HistoryConflict):
            st.append("wf-1", stale, events[stale])
    with pytest.raises(HistoryConflict):                      # gap: a 5th event on a 3-long log
        st.append("wf-1", 4, chain(n=5)[4])
    with pytest.raises(HistoryConflict):                      # seq does not match the expected length
        st.append("wf-1", 3, events[0])
    with pytest.raises(HistoryConflict):                      # instance id mismatch
        st.append("other", 0, events[0])
    assert st.read("wf-1") == tuple(events)                   # conflicts wrote nothing


def test_workflow_history_survives_a_restart(db_env):
    new, _ = db_env
    st = PgWorkflowHistoryStore(new(), "7")
    events = chain("wf-r")
    for i, e in enumerate(events):
        st.append("wf-r", i, e)
    st.put_activity_result("wf-r:0:a", {"ok": True})
    again = PgWorkflowHistoryStore(new(), "7")                # new engine + store = restart
    assert again.read("wf-r") == tuple(events)
    assert again.get_activity_result("wf-r:0:a") == {"ok": True}
    again.append("wf-r", 3, make_event(KEY, "wf-r", 3, "activity_scheduled", {}, "2026-01-01T00:00:09+00:00", events[-1].hash))
    assert len(again.read("wf-r")) == 4


def test_activity_result_is_first_write_wins(db_env):
    new, _ = db_env
    st = PgWorkflowHistoryStore(new(), "7")
    assert st.get_activity_result("k") is None
    assert st.put_activity_result("k", {"a": 1, "b": [2]}) == {"a": 1, "b": [2]}
    assert st.put_activity_result("k", {"a": 999}) == {"a": 1, "b": [2]}      # the stored result, not the new one
    assert st.get_activity_result("k") == {"a": 1, "b": [2]}


def test_two_tenants_share_instance_ids_and_keys_without_seeing_each_other(db_env):
    new, _ = db_env
    f = new()
    s1, s2 = PgWorkflowHistoryStore(f, "1"), PgWorkflowHistoryStore(f, "2")
    e1, e2 = chain("same", 2), chain("same", 3)
    for i, e in enumerate(e1):
        s1.append("same", i, e)
    for i, e in enumerate(e2):
        s2.append("same", i, e)                               # same instance id, no collision
    assert len(s1.read("same")) == 2 and len(s2.read("same")) == 3
    s1.put_activity_result("k", {"t": 1}); s2.put_activity_result("k", {"t": 2})
    assert s1.get_activity_result("k") == {"t": 1} and s2.get_activity_result("k") == {"t": 2}
    assert PgWorkflowHistoryStore(f, "3").read("same") == () and PgWorkflowHistoryStore(f, "3").get_activity_result("k") is None
    with pytest.raises(ValueError):
        PgWorkflowHistoryStore(f, "")


def test_pg_rls_isolates_workflow_tables_for_the_application_role(pg_engine):
    role, url = _make_app_role(pg_engine)
    app_engine = create_engine(url)
    try:
        app = sessionmaker(bind=app_engine, expire_on_commit=False)
        s1, s2 = PgWorkflowHistoryStore(app, "1"), PgWorkflowHistoryStore(app, "2")
        for st, tid in ((s1, "1"), (s2, "2")):
            for i, e in enumerate(chain(f"wf-{tid}", 2)):
                st.append(f"wf-{tid}", i, e)
            st.put_activity_result(f"k-{tid}", {"t": tid})
        assert s1.read("wf-2") == () and s2.read("wf-1") == ()           # tenant filter AND RLS
        assert s1.get_activity_result("k-2") is None
        with app() as db:                                                  # no tenant scope: nothing visible or writable
            for table in ("workflow_history_events", "workflow_activity_results"):
                assert db.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0
        with app() as db:
            db.execute(text("SELECT set_config('app.current_org_id', '1', true)"))
            assert db.execute(text("SELECT count(*) FROM workflow_history_events")).scalar() == 2
            assert db.execute(text("SELECT count(*) FROM workflow_history_events WHERE tenant_id = '2'")).scalar() == 0
            with pytest.raises(DBAPIError, match="row-level security"):    # writing as tenant 2 while scoped to 1
                db.execute(text("INSERT INTO workflow_activity_results VALUES ('2', 'forged', '{}')"))
        with app() as db:
            with pytest.raises(DBAPIError, match="row-level security"):
                db.execute(text("INSERT INTO workflow_history_events VALUES ('1', 'x', 0, 't', '{}', 'ts', '', 'h')"))
        # the ledger is platform-wide by design (no tenant on the port): the app role can consume without a scope
        assert PgDecisionLedgerStore(app).consume("app-role-d", NOW + timedelta(hours=1)) is True
    finally:
        app_engine.dispose()
        with pg_engine.begin() as c:
            c.execute(text(f"DROP OWNED BY {role}")); c.execute(text(f"DROP ROLE {role}"))
