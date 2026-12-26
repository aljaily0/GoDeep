"""Per-activity leases (Phase 6): a long activity keeps its lease for its own worst-case run time, so a second worker
cannot take it over and run it a second time while the first is still working. Short activities keep the default."""
from datetime import datetime, timedelta, timezone

import pytest

from aurora.workflow import AdvanceStatus, InMemoryWorkflowHistoryStore, InProcessWorkflowEngine


class Crash(BaseException):
    """Simulated worker death mid-activity: the lease stays in the history."""


class Clock:
    def __init__(self):
        self.now = datetime(2030, 1, 1, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


def wf(ctx, inp):
    a = yield ctx.activity("slow", {"n": 1})
    b = yield ctx.activity("fast", {"n": a["n"]})
    return b


def _engines(store, clock, runs, crash_in):
    def act(name):
        def fn(inp, key):
            runs.append((name, key))
            if name in crash_in:
                crash_in.discard(name)
                raise Crash()
            return {"n": inp["n"] + 1}
        return fn

    acts = {"slow": act("slow"), "fast": act("fast")}
    kw = dict(clock=clock, lease_seconds=60, activity_leases={"slow": 1200})
    return (InProcessWorkflowEngine(store, {"wf": wf}, acts, worker_id="w1", **kw),
            InProcessWorkflowEngine(store, {"wf": wf}, acts, worker_id="w2", **kw))


def test_a_long_activity_is_not_taken_over_before_its_own_lease_expires():
    store, clock, runs = InMemoryWorkflowHistoryStore(), Clock(), []
    w1, w2 = _engines(store, clock, runs, {"slow"})
    w1.start("i1", "wf", {}, "t1")
    with pytest.raises(Crash):
        w1.advance("i1")                                  # w1 is "still running" slow (or died) holding its lease
    clock.advance(600)                                    # far beyond the 60 s default lease ...
    r = w2.advance("i1")
    assert r.status == AdvanceStatus.BUSY and "w1" in r.reason   # ... but inside slow's 1200 s lease: never re-run
    assert runs == [("slow", runs[0][1])]
    clock.advance(601)                                    # the long lease has now expired: a real crash is recovered
    r = w2.advance("i1")
    assert r.status == AdvanceStatus.COMPLETED and r.result == {"n": 3}
    assert [n for n, _ in runs] == ["slow", "slow", "fast"] and runs[0][1] == runs[1][1]   # same idempotency key


def test_activities_without_an_override_keep_the_default_lease():
    store, clock, runs = InMemoryWorkflowHistoryStore(), Clock(), []
    w1, w2 = _engines(store, clock, runs, {"fast"})
    w1.start("i1", "wf", {}, "t1")
    with pytest.raises(Crash):
        w1.advance("i1")                                  # slow completes, fast crashes holding a 60 s lease
    assert w1.lease_for("fast") == 60 and w1.lease_for("slow") == 1200
    clock.advance(30)
    assert w2.advance("i1").status == AdvanceStatus.BUSY
    clock.advance(31)
    assert w2.advance("i1").status == AdvanceStatus.COMPLETED


@pytest.mark.parametrize("bad", [{"lease_seconds": 0}, {"activity_leases": {"slow": 0}}, {"activity_leases": {"x": -5}}])
def test_non_positive_leases_are_refused(bad):
    kw = {"lease_seconds": 60, **bad}
    with pytest.raises(ValueError):
        InProcessWorkflowEngine(InMemoryWorkflowHistoryStore(), {"wf": wf}, {}, worker_id="w", **kw)
