"""Durable workflow engine: replay, determinism, retries, timers, crash recovery, tamper, races."""
import dataclasses
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from aurora.workflow import (
    ACT_COMPLETED, AdvanceStatus, HistoryConflict, InMemoryWorkflowHistoryStore,
    InProcessWorkflowEngine, NonRetryableError, RetryPolicy, WorkflowEngine,
    WorkflowHistoryStore, ActivityError, make_event,
)
from aurora.ports import InMemoryKillSwitchStore


class Crash(BaseException):
    """Simulated worker death (not an Exception: the engine must not swallow it)."""


class Clock:
    def __init__(self):
        self.now = datetime(2030, 1, 1, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


def wf_two(ctx, inp):
    a = yield ctx.activity("inc", {"n": inp["n"]})
    b = yield ctx.activity("inc", {"n": a["n"]})
    return {"n": b["n"]}


def wf_wait(ctx, inp):
    sig = yield ctx.wait_signal("go", 100)
    return {"got": sig}


def wf_retry(ctx, inp):
    try:
        r = yield ctx.activity("flaky", {}, retry=RetryPolicy(max_attempts=3,
                                                              initial_backoff_seconds=10))
    except ActivityError as e:
        return {"failed": e.error}
    return r


class Env:
    def __init__(self, workflows=None, store=None, clock=None, kill=None):
        self.calls, self.clock = [], clock or Clock()
        self.store = store or InMemoryWorkflowHistoryStore()
        self.kill = kill or InMemoryKillSwitchStore()
        self.workflows = workflows or {"two": wf_two, "wait": wf_wait, "retry": wf_retry}
        self.acts = {"inc": self.inc, "flaky": self.flaky}
        self.fail_times = 0

    def inc(self, i, key):
        self.calls.append(key)
        return {"n": i["n"] + 1}

    def flaky(self, i, key):
        self.calls.append(key)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("boom")
        return {"ok": True}

    def engine(self, worker="w1", **kw):
        return InProcessWorkflowEngine(self.store, self.workflows, self.acts, worker_id=worker,
                                       clock=self.clock, kill_switches=self.kill, **kw)


def test_ports_are_protocols():
    e = Env()
    assert isinstance(e.store, WorkflowHistoryStore)
    assert isinstance(e.engine(), WorkflowEngine)


def test_happy_path_and_replay_determinism():
    e = Env()
    eng = e.engine()
    eng.start("i1", "two", {"n": 1}, "t1")
    r = eng.advance("i1")
    assert r.status == AdvanceStatus.COMPLETED and r.result == {"n": 3}
    assert e.calls == ["i1:0:inc", "i1:1:inc"]
    s1 = eng.state("i1")
    n = len(e.calls)
    s2 = e.engine("other").state("i1")            # a fresh worker rebuilds identical state
    assert (s1.status, s1.result, s1.events) == (s2.status, s2.result, s2.events)
    assert len(e.calls) == n                      # replay never runs activities
    assert eng.advance("i1").status == AdvanceStatus.COMPLETED and len(e.calls) == n


def test_nondeterministic_code_fails_closed():
    e = Env()
    e.engine().start("i1", "two", {"n": 1}, "t1")
    e.engine().advance("i1")
    calls = len(e.calls)

    def changed(ctx, inp):                        # code changed after history was written
        a = yield ctx.activity("other_name", {"n": inp["n"]})
        return a
    e2 = Env(workflows={"two": changed}, store=e.store, clock=e.clock)
    r = e2.engine().advance("i1")
    assert r.status == AdvanceStatus.FAILED_CLOSED and "NonDeterminism" in r.reason
    assert len(e.calls) == calls and not e2.calls


def test_nondeterministic_input_digest_detected():
    e = Env()
    eng = e.engine()
    eng.start("i1", "two", {"n": 1}, "t1")
    eng.advance("i1")

    def changed(ctx, inp):
        a = yield ctx.activity("inc", {"n": inp["n"] + 100})   # different input
        return a
    r = Env(workflows={"two": changed}, store=e.store, clock=e.clock).engine().advance("i1")
    assert r.status == AdvanceStatus.FAILED_CLOSED


def test_tampered_history_fails_closed_and_runs_nothing():
    e = Env()
    eng = e.engine()
    eng.start("i1", "two", {"n": 1}, "t1")
    eng.advance("i1")
    e.calls.clear()
    log = e.store._logs["i1"]
    i = next(k for k, ev in enumerate(log) if ev.type == ACT_COMPLETED)
    log[i] = dataclasses.replace(log[i], data={"seq": 0, "result": {"n": 999}})
    r = eng.advance("i1")
    assert r.status == AdvanceStatus.FAILED_CLOSED and "HistoryCorrupt" in r.reason
    assert eng.signal("i1", "go", {"x": 1}) is False
    assert not e.calls


def test_deleted_middle_event_detected():
    e = Env()
    e.engine().start("i1", "two", {"n": 1}, "t1")
    e.engine().advance("i1")
    del e.store._logs["i1"][2]
    assert e.engine().advance("i1").status == AdvanceStatus.FAILED_CLOSED


def test_keyed_chain_resists_recomputed_hashes():
    e = Env()
    eng = e.engine(history_key=b"k" * 32)
    eng.start("i1", "two", {"n": 1}, "t1")
    eng.advance("i1")
    log = e.store._logs["i1"]                     # attacker rewrites history with plain sha256
    forged, prev = [], ""
    for ev in log:
        data = {"seq": 0, "result": {"n": 999}} if ev.type == ACT_COMPLETED and ev.seq == 4 else ev.data
        f = make_event(b"", "i1", ev.seq, ev.type, data, ev.ts, prev)
        forged.append(f)
        prev = f.hash
    e.store._logs["i1"] = forged
    assert eng.advance("i1").status == AdvanceStatus.FAILED_CLOSED


def test_durable_timer_expiry_and_signal():
    e = Env()
    eng = e.engine()
    eng.start("i1", "wait", {}, "t1")
    r = eng.advance("i1")
    assert r.status == AdvanceStatus.WAITING and r.wake_at == e.clock.now + timedelta(seconds=100)
    e.clock.advance(99)
    assert eng.advance("i1").status == AdvanceStatus.WAITING
    e.clock.advance(2)
    r = eng.advance("i1")                          # timer fired: None
    assert r.status == AdvanceStatus.COMPLETED and r.result == {"got": None}
    assert eng.signal("i1", "go", {"a": 1}) is False   # finished: signal refused

    eng.start("i2", "wait", {}, "t1")
    assert eng.signal("i2", "go", {"a": 1}) is True    # signal before the wait is buffered
    assert eng.advance("i2").result == {"got": {"a": 1}}


def test_timer_survives_restart_with_other_worker():
    e = Env()
    e.engine("w1").start("i1", "wait", {}, "t1")
    e.engine("w1").advance("i1")
    e.clock.advance(150)                           # w1 "dies"; w2 sees the persisted timer
    assert e.engine("w2").advance("i1").result == {"got": None}


def test_retry_backoff_same_idempotency_key_then_success():
    e = Env()
    e.fail_times = 2
    eng = e.engine()
    eng.start("i1", "retry", {}, "t1")
    r = eng.advance("i1")
    assert r.status == AdvanceStatus.WAITING and r.wake_at == e.clock.now + timedelta(seconds=10)
    assert eng.advance("i1").status == AdvanceStatus.WAITING    # backoff not elapsed
    e.clock.advance(10)
    assert eng.advance("i1").status == AdvanceStatus.WAITING    # second failure: 20s backoff
    e.clock.advance(20)
    assert eng.advance("i1").result == {"ok": True}
    assert e.calls == ["i1:0:flaky"] * 3                         # same key every attempt


def test_retries_exhausted_raises_into_workflow():
    e = Env()
    e.fail_times = 99
    eng = e.engine()
    eng.start("i1", "retry", {}, "t1")
    for _ in range(3):
        eng.advance("i1")
        e.clock.advance(100)
    assert eng.advance("i1").result == {"failed": "RuntimeError"}
    assert len(e.calls) == 3


def test_non_retryable_fails_immediately():
    e = Env()
    e.acts["flaky"] = lambda i, k: (_ for _ in ()).throw(NonRetryableError("no"))
    eng = e.engine()
    eng.start("i1", "retry", {}, "t1")
    assert eng.advance("i1").result == {"failed": "NonRetryableError"}


def test_crash_mid_activity_resumes_after_lease_with_same_key():
    e = Env()
    state = {"crash": True}

    def inc(i, key):
        e.calls.append(key)
        if state["crash"]:
            state["crash"] = False
            raise Crash()
        return {"n": i["n"] + 1}
    e.acts["inc"] = inc
    e.engine("w1").start("i1", "two", {"n": 1}, "t1")
    with pytest.raises(Crash):
        e.engine("w1").advance("i1")
    w2 = e.engine("w2")
    r = w2.advance("i1")                           # w1's lease is still live
    assert r.status == AdvanceStatus.BUSY
    e.clock.advance(61)
    r = w2.advance("i1")
    assert r.status == AdvanceStatus.COMPLETED and r.result == {"n": 3}
    assert e.calls == ["i1:0:inc", "i1:0:inc", "i1:1:inc"]    # at-least-once, same key


class CrashOnCompletedAppend:
    """Store wrapper: the worker dies after the activity ran but before its result was logged."""

    def __init__(self, inner):
        self.inner, self.armed = inner, True

    def append(self, iid, n, ev):
        if self.armed and ev.type == ACT_COMPLETED:
            self.armed = False
            raise Crash()
        self.inner.append(iid, n, ev)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_crash_after_execution_never_reexecutes_completed_activity():
    e = Env()
    crashing = CrashOnCompletedAppend(e.store)
    e.store = crashing
    e.engine("w1").start("i1", "two", {"n": 1}, "t1")
    with pytest.raises(Crash):
        e.engine("w1").advance("i1")
    assert e.calls == ["i1:0:inc"]
    e.clock.advance(61)
    r = e.engine("w2").advance("i1")
    assert r.status == AdvanceStatus.COMPLETED and r.result == {"n": 3}
    assert e.calls == ["i1:0:inc", "i1:1:inc"]     # first key executed exactly once


def test_attempts_exhausted_by_crashes_fails_closed_into_workflow():
    e = Env()

    def inc(i, key):
        e.calls.append(key)
        raise Crash()
    e.acts["inc"] = inc

    def wf(ctx, inp):
        try:
            yield ctx.activity("inc", {"n": 1}, retry=RetryPolicy(max_attempts=2))
        except ActivityError as exc:
            return {"failed": exc.error}
    e.workflows["c"] = wf
    e.engine().start("i1", "c", {}, "t1")
    for _ in range(2):
        with pytest.raises(Crash):
            e.engine().advance("i1")
        e.clock.advance(61)
    assert e.engine().advance("i1").result == {"failed": "attempts_exhausted"}
    assert len(e.calls) == 2


def test_kill_switch_halts_before_next_step_terminally():
    e = Env()
    e.engine().start("i1", "two", {"n": 1}, "t1")
    e.kill.set_tenant("t1", True)
    r = e.engine().advance("i1")
    assert r.status == AdvanceStatus.HALTED and not e.calls
    e.kill.set_tenant("t1", False)                  # resuming the switch does not revive it
    assert e.engine().advance("i1").status == AdvanceStatus.HALTED and not e.calls
    # global switch, and a different tenant is unaffected
    e.engine().start("i2", "two", {"n": 1}, "t2")
    e.kill.set_global(True)
    assert e.engine().advance("i2").status == AdvanceStatus.HALTED


def test_kill_switch_store_error_fails_closed():
    class Broken:
        def is_global(self):
            raise RuntimeError("db down")
        is_tenant = is_global
    e = Env(kill=Broken())
    e.engine().start("i1", "two", {"n": 1}, "t1")
    assert e.engine().advance("i1").status == AdvanceStatus.HALTED and not e.calls


def test_second_worker_is_busy_while_first_holds_lease():
    e = Env()
    seen = []

    def inc(i, key):
        e.calls.append(key)
        seen.append(e.engine("w2").advance("i1").status)    # w2 tries while w1 is mid-activity
        return {"n": i["n"] + 1}
    e.acts["inc"] = inc
    e.engine("w1").start("i1", "two", {"n": 1}, "t1")
    assert e.engine("w1").advance("i1").status == AdvanceStatus.COMPLETED
    assert seen == [AdvanceStatus.BUSY, AdvanceStatus.BUSY]
    assert e.calls == ["i1:0:inc", "i1:1:inc"]


def test_append_race_loser_gets_conflict_and_store_rejects_stale_append():
    e = Env()
    e.engine("w1").start("i1", "two", {"n": 1}, "t1")
    events = e.store.read("i1")
    stale = make_event(b"", "i1", len(events), "signal_received", {"name": "x", "payload": {}},
                       e.clock().isoformat(), events[-1].hash)
    e.store.append("i1", len(events), stale)
    with pytest.raises(HistoryConflict):
        e.store.append("i1", len(events), stale)


def test_many_threads_cannot_double_execute():
    e = Env()
    lock = threading.Lock()

    def inc(i, key):
        time.sleep(0.02)
        with lock:
            e.calls.append(key)
        return {"n": i["n"] + 1}
    e.acts["inc"] = inc
    e.engine().start("i1", "two", {"n": 1}, "t1")
    results = []

    def worker(n):
        eng = e.engine(f"w{n}")
        for _ in range(500):
            r = eng.advance("i1")
            if r.status in (AdvanceStatus.COMPLETED, AdvanceStatus.FAILED_CLOSED):
                results.append(r)
                return
            time.sleep(0.005)
    ts = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    [t.start() for t in ts]
    [t.join(timeout=30) for t in ts]
    assert len(results) == 6 and all(r.status == AdvanceStatus.COMPLETED for r in results)
    assert sorted(e.calls) == ["i1:0:inc", "i1:1:inc"]
    assert e.engine().state("i1").result == {"n": 3}


def test_start_twice_rejected_and_bad_timeout_rejected():
    e = Env()
    eng = e.engine()
    eng.start("i1", "two", {"n": 1}, "t1")
    with pytest.raises(Exception):
        eng.start("i1", "two", {"n": 1}, "t1")
    from aurora.workflow import WorkflowContext
    with pytest.raises(ValueError):
        WorkflowContext("i", "t").wait_signal("x", 0)


def test_temporal_adapter_is_an_unwired_stub():
    import importlib.util
    from aurora.temporal_adapter import TemporalUnavailableError, TemporalWorkflowEngine
    if importlib.util.find_spec("temporalio"):
        pytest.skip("temporalio installed; stub still unimplemented")
    with pytest.raises(TemporalUnavailableError):
        TemporalWorkflowEngine()
