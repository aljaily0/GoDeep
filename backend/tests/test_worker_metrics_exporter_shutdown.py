"""The worker metrics exporter stops promptly on SIGTERM/SIGINT.

Regression (Phase 7, real container run): as PID 1 it ignored SIGTERM, so `docker stop` waited the full grace period
and SIGKILLed it (exit 137).
"""
import signal
import threading
import time

import worker_metrics_exporter as exporter


class _FakeRedis:
    def hgetall(self, _key):
        return {}


def _patch(monkeypatch):
    monkeypatch.setattr(exporter, "redis_client", lambda: _FakeRedis())
    monkeypatch.setattr(exporter, "start_http_server", lambda _port: None)


def test_loop_exits_promptly_when_stop_is_set(monkeypatch):
    _patch(monkeypatch)
    stop = threading.Event()
    t = threading.Thread(target=exporter.main, args=(stop,), daemon=True)
    t.start()
    time.sleep(0.2)
    started = time.monotonic()
    stop.set()
    t.join(timeout=3)
    assert not t.is_alive()
    assert time.monotonic() - started < 2   # not the 5 s poll interval: the wait is interruptible


def test_stop_handlers_set_the_event_on_sigterm_and_sigint(monkeypatch):
    installed = {}
    monkeypatch.setattr(exporter.signal, "signal", lambda signum, handler: installed.__setitem__(signum, handler))
    stop = threading.Event()
    exporter.install_stop_handlers(stop)
    assert set(installed) == {signal.SIGTERM, signal.SIGINT}
    installed[signal.SIGTERM](signal.SIGTERM, None)
    assert stop.is_set()
    stop.clear()
    installed[signal.SIGINT](signal.SIGINT, None)
    assert stop.is_set()


def test_collection_still_runs_before_stop(monkeypatch):
    _patch(monkeypatch)
    calls = []
    stop = threading.Event()

    def fake_collect(_client):
        calls.append(1)
        stop.set()

    monkeypatch.setattr(exporter, "collect", fake_collect)
    exporter.main(stop)
    assert calls == [1]
    assert exporter.EXPORTER_REDIS_UP._value.get() == 1
