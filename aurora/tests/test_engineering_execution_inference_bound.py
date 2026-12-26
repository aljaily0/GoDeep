"""Hardening: cancelled inferences that cannot be interrupted must not pile up without bound (fake gateway, no network)."""
from __future__ import annotations

import threading
import time

import pytest

from aurora.engineering.execution import ExecutionCancelled, GatewayCodingWorker
from aurora.engineering.execution import codegen as cg
from aurora.engineering.execution.codegen import CodegenError, termination_reason
from test_engineering_execution_codegen import PLAN, ctx_for, repo  # noqa: F401  (fixture re-export)


class StuckGateway:
    """Ignores the cancel token and blocks until released (an un-interruptible provider call)."""

    def __init__(self):
        self.release = threading.Event()
        self.calls = 0

    def infer(self, req, **_kw):
        self.calls += 1
        self.release.wait(30)
        raise RuntimeError("released")


@pytest.fixture(autouse=True)
def _clean_registry():
    cg._ABANDONED.clear()
    yield
    cg._ABANDONED.clear()


def _cancelled_worker(gw, repo):
    return GatewayCodingWorker(gw, ctx_for(repo), cancel_check=lambda: True, poll_seconds=0.01)


def test_uninterruptible_cancelled_inferences_are_bounded_and_then_fail_closed(repo, monkeypatch):
    monkeypatch.setattr(cg, "MAX_ABANDONED_INFERENCES", 2)
    # shorten the 2 s grace join so the test is quick
    gw = StuckGateway()
    try:
        for _ in range(2):
            with pytest.raises(ExecutionCancelled):
                _cancelled_worker(gw, repo).generate()
        assert cg.abandoned_inference_count() == 2 and gw.calls == 2
        w = _cancelled_worker(gw, repo)
        with pytest.raises(CodegenError) as ei:
            w.generate()
        assert ei.value.code == "inference_capacity_exceeded"
        assert gw.calls == 2                                   # no third provider call was made
        assert w.inference["termination"] == "capacity_exceeded" and w.last is None
    finally:
        gw.release.set()
    deadline = time.monotonic() + 10
    while cg.abandoned_inference_count() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert cg.abandoned_inference_count() == 0                 # finished threads are released
    gw2 = StuckGateway()
    gw2.release.set()
    w = GatewayCodingWorker(gw2, ctx_for(repo))
    with pytest.raises(RuntimeError):
        w.generate()                                           # capacity is available again: the call goes through
    assert gw2.calls == 1


def test_interruptible_cancellation_leaves_no_abandoned_thread(repo):
    class Responsive:
        def infer(self, req, *, cancel=None):
            cancel._event.wait(10)                            # the adapter closes the client => returns at once
            raise RuntimeError("closed")
    for _ in range(10):
        with pytest.raises(ExecutionCancelled):
            _cancelled_worker(Responsive(), repo).generate()
    assert cg.abandoned_inference_count() == 0


def test_capacity_termination_reason_is_stable():
    assert termination_reason(CodegenError("inference_capacity_exceeded", "x")) == "capacity_exceeded"
    assert termination_reason(CodegenError("other", "x")) == "provider_error"
