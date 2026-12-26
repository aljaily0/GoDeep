"""Runnable event consumer process: `python -m app.event_consumer_worker` (Phase 7, work package 1).

Wires the existing `EventConsumer` framework (app/event_consumer.py: inbox, per-aggregate version cursor, tenant scope, poison
stream, XAUTOCLAIM recovery) to the first real handler registry (app/event_handlers.py). It adds only the process around it:

  * configuration from the environment with validated bounds (`AURORA_EVENT_CONSUMER_*`, see WorkerConfig); a bad value exits 2.
  * startup fails CLOSED: Redis and the database must answer within bounded retries, else the process exits 3 (Redis) / 4 (database)
    and the container orchestrator restarts it; it never runs half-connected.
  * graceful shutdown on SIGTERM/SIGINT: the message being processed always finishes (its transaction is never interrupted); fetched
    but unstarted messages stay pending and are re-claimed later. The drain is bounded (`DRAIN_SECONDS`); if the loop does not stop
    in time the process exits 5. Even then nothing is half-applied: the handler transaction and the inbox row commit atomically, the
    message is not acknowledged before the commit, so it is redelivered and deduplicated.
  * crash recovery: pending entries of a dead consumer are re-claimed (XAUTOCLAIM, cursor iterated with next_id) by this or any other
    consumer id after `CLAIM_MIN_IDLE_MS`.
  * a worker heartbeat (register_worker_heartbeat), Prometheus metrics (app/metrics.py) on `METRICS_PORT`, structured JSON logs.
  * a tiny stdlib HTTP health server on `HEALTH_PORT`: GET /health (liveness) and GET /health/ready (database SELECT 1, Redis PING,
    consumer group exists, loop iterated successfully recently). Responses carry check names only, never error text.

Exit codes: 0 clean stop, 2 configuration, 3 Redis unreachable at startup, 4 database unreachable at startup, 5 drain timeout.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Mapping

from sqlalchemy import text

from app.event_consumer import DEFAULT_GROUP, EventConsumer, run_consumer_loop
from app.event_handlers import CONSUMER_NAME, HANDLERS
from app.metrics import EVENT_CONSUMER_LAST_SUCCESS, EVENT_CONSUMER_LOOP_FAILURES

log = logging.getLogger("ai_business_os.event_consumer_worker")

EXIT_OK, EXIT_CONFIG, EXIT_REDIS, EXIT_DB, EXIT_DRAIN, EXIT_RLS = 0, 2, 3, 4, 5, 6
ENV = "AURORA_EVENT_CONSUMER_"


class ConfigError(ValueError):
    pass


class StartupError(RuntimeError):
    def __init__(self, code: int, dependency: str):
        super().__init__(f"{dependency} unreachable at startup")
        self.code, self.dependency = code, dependency


@dataclass(frozen=True)
class WorkerConfig:
    name: str = CONSUMER_NAME
    consumer_id: str = ""
    group: str = DEFAULT_GROUP
    batch: int = 10
    block_ms: int = 2000                 # must stay below the Redis client socket timeout (5 s)
    claim_min_idle_ms: int = 60_000
    max_deliveries: int = 5
    drain_seconds: float = 20.0
    startup_retries: int = 10
    startup_delay_seconds: float = 2.0
    ready_max_age_seconds: float = 60.0
    health_host: str = "0.0.0.0"
    health_port: int = 9203
    metrics_port: int = 9202
    heartbeat_seconds: float = 15.0
    gauge_seconds: float = 10.0

    BOUNDS = {"batch": (1, 100), "block_ms": (100, 4000), "claim_min_idle_ms": (1000, 3_600_000), "max_deliveries": (1, 50),
              "drain_seconds": (1, 120), "startup_retries": (1, 60), "startup_delay_seconds": (0.1, 30),
              "ready_max_age_seconds": (5, 3600), "health_port": (1, 65535), "metrics_port": (1, 65535),
              "heartbeat_seconds": (1, 300), "gauge_seconds": (1, 300)}

    def validate(self) -> "WorkerConfig":
        if not self.name or len(self.name) > 80:
            raise ConfigError("consumer name must be 1..80 characters")
        if not self.consumer_id or len(self.consumer_id) > 120:
            raise ConfigError("consumer id must be 1..120 characters")
        if not self.group or len(self.group) > 120:
            raise ConfigError("consumer group must be 1..120 characters")
        for field, (low, high) in self.BOUNDS.items():
            if not low <= getattr(self, field) <= high:
                raise ConfigError(f"{field} must be between {low} and {high}")
        return self

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "WorkerConfig":
        env = os.environ if env is None else env
        values: dict = {}
        for field, default in cls.__dataclass_fields__.items():
            if field == "BOUNDS":
                continue
            raw = env.get(ENV + field.upper())
            if raw is None or raw == "":
                continue
            kind = type(cls.__dataclass_fields__[field].default)
            try:
                values[field] = kind(raw) if kind is not str else raw.strip()
            except ValueError:
                raise ConfigError(f"{ENV}{field.upper()} is not a valid {kind.__name__}") from None
        values.setdefault("consumer_id", f"{socket.gethostname()}-{os.getpid()}")
        return cls(**values).validate()


class ConsumerService:
    """The consumer loop plus its health surface. Constructed with injected Redis / session factory so tests need no network."""

    def __init__(self, config: WorkerConfig, redis, session_factory: Callable, *, handlers=None, stream: str | None = None,
                 sleep: Callable[[float], None] = time.sleep, heartbeat: Callable[..., None] | None = None):
        self.config, self.redis, self.session_factory, self._sleep = config, redis, session_factory, sleep
        self.consumer = EventConsumer(
            redis, session_factory, name=config.name, handlers=HANDLERS if handlers is None else handlers, stream=stream,
            group=config.group, consumer_id=config.consumer_id, max_deliveries=config.max_deliveries,
            claim_min_idle_ms=config.claim_min_idle_ms)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._http: ThreadingHTTPServer | None = None
        self._last_ok = 0.0                 # monotonic time of the last loop iteration that succeeded
        self._last_heartbeat = self._last_gauges = 0.0
        self._heartbeat = heartbeat
        self.exit_code = EXIT_OK

    # -- startup -------------------------------------------------------------------------------------------------------
    def check_database(self) -> bool:
        try:
            with self.session_factory() as db:
                db.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    def check_redis(self) -> bool:
        try:
            return bool(self.redis.ping())
        except Exception:
            return False

    def check_group(self) -> bool:
        try:
            return any((g.get("name").decode() if isinstance(g.get("name"), bytes) else g.get("name")) == self.consumer.group
                       for g in self.redis.xinfo_groups(self.consumer.stream))
        except Exception:
            return False

    def startup(self) -> None:
        """Wait (bounded) for Redis and the database, then create the consumer group. Raises StartupError (fail closed)."""
        for dependency, check, code in (("redis", self.check_redis, EXIT_REDIS), ("database", self.check_database, EXIT_DB)):
            for attempt in range(1, self.config.startup_retries + 1):
                if check():
                    break
                log.warning("%s not reachable (attempt %d/%d)", dependency, attempt, self.config.startup_retries)
                if attempt < self.config.startup_retries:
                    self._sleep(self.config.startup_delay_seconds)
            else:
                raise StartupError(code, dependency)
        try:
            self.consumer.ensure_group()
        except Exception:
            raise StartupError(EXIT_REDIS, "redis") from None
        self._last_ok = time.monotonic()

    # -- health --------------------------------------------------------------------------------------------------------
    def liveness(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def readiness(self) -> tuple[bool, dict[str, bool]]:
        checks = {"database": self.check_database(), "redis": self.check_redis()}
        checks["group"] = checks["redis"] and self.check_group()
        checks["loop"] = self.liveness() and (time.monotonic() - self._last_ok) <= self.config.ready_max_age_seconds
        return all(checks.values()), checks

    def _start_health_server(self) -> None:
        service = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, status: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):                                     # noqa: N802 (stdlib API)
                path = self.path.split("?", 1)[0].rstrip("/")
                if path == "/health":
                    ok = service.liveness()
                    self._send(200 if ok else 503, {"status": "ok" if ok else "stopping"})
                elif path == "/health/ready":
                    ok, checks = service.readiness()
                    self._send(200 if ok else 503, {"status": "ready" if ok else "not_ready", "checks": checks})
                else:
                    self._send(404, {"status": "not_found"})

            def log_message(self, *args):                          # no access log noise
                pass

        self._http = ThreadingHTTPServer((self.config.health_host, self.config.health_port), Handler)
        self._http.daemon_threads = True
        threading.Thread(target=self._http.serve_forever, name="event-consumer-health", daemon=True).start()

    @property
    def health_port(self) -> int:
        return self._http.server_address[1] if self._http else self.config.health_port

    # -- loop ----------------------------------------------------------------------------------------------------------
    def _tick(self, ok: bool) -> None:
        now = time.monotonic()
        if ok:
            self._last_ok = now
            EVENT_CONSUMER_LAST_SUCCESS.labels(self.config.name).set_to_current_time()
        else:
            EVENT_CONSUMER_LOOP_FAILURES.labels(self.config.name).inc()
        if now - self._last_heartbeat >= self.config.heartbeat_seconds:
            self._last_heartbeat = now
            try:
                (self._heartbeat or _register_heartbeat)(self.config.consumer_id, "event-consumer", client=self.redis)
            except Exception:
                log.warning("worker heartbeat not registered (redis error)")
        if now - self._last_gauges >= self.config.gauge_seconds:
            self._last_gauges = now
            self.consumer.refresh_gauges()

    def _loop(self) -> None:
        run_consumer_loop(self.consumer, self._stop.is_set, batch=self.config.batch, block_ms=self.config.block_ms,
                          sleep=self._interruptible_sleep, on_tick=self._tick)

    def _interruptible_sleep(self, seconds: float) -> None:
        self._stop.wait(seconds)

    def start(self) -> None:
        self._start_health_server()
        self._thread = threading.Thread(target=self._loop, name="event-consumer-loop", daemon=True)
        self._thread.start()

    def request_stop(self, *_args) -> None:
        self._stop.set()

    def stop_and_drain(self) -> int:
        """Ask the loop to stop and wait (bounded) for it; returns the exit code."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.config.drain_seconds)
            if self._thread.is_alive():
                log.error("drain timeout after %.0fs: exiting; the in-flight message stays unacknowledged and is redelivered",
                          self.config.drain_seconds)
                self.exit_code = EXIT_DRAIN
        if self._http is not None:
            self._http.shutdown()
            self._http.server_close()
        return self.exit_code

    def run(self) -> int:
        self.start()
        log.info("event consumer started", extra={"consumer": self.config.name, "consumer_id": self.config.consumer_id,
                                                  "stream": self.consumer.stream, "group": self.consumer.group})
        self._stop.wait()
        code = self.stop_and_drain()
        log.info("event consumer stopped", extra={"consumer": self.config.name, "exit_code": code})
        return code


def _register_heartbeat(worker_id: str, role: str, *, client) -> None:
    from app.distributed_runtime import register_worker_heartbeat
    register_worker_heartbeat(worker_id, role, client=client)


def check_rls(engine, environment: str) -> bool:
    """The consumer writes tenant rows through the runtime role, so it runs the API's startup RLS check: it sets
    aurora_rls_check_* (otherwise this process exports the gauge at its default 0 and AuroraRlsCheckNotOk fires
    falsely) and, in strict environments, refuses to start when the role bypasses RLS or RLS is not forced."""
    from app.enterprise_core import enforce_rls_role
    try:
        enforce_rls_role(engine, environment, logger=log)
    except RuntimeError as exc:
        log.error("startup failed closed: %s (exit %d)", exc, EXIT_RLS)
        return False
    return True


def main() -> int:
    from app.observability import configure_worker_logging
    configure_worker_logging()
    try:
        config = WorkerConfig.from_env()
    except ConfigError as exc:
        log.error("invalid configuration: %s", exc)
        return EXIT_CONFIG
    from prometheus_client import start_http_server
    from app.db import SessionLocal
    from app.distributed_runtime import redis_client
    start_http_server(config.metrics_port)
    try:
        redis = redis_client()
    except ValueError as exc:            # e.g. a malformed REDIS_SENTINEL_NODES entry
        log.error("invalid Redis configuration: %s", exc)
        return EXIT_CONFIG
    service = ConsumerService(config, redis, SessionLocal)
    try:
        service.startup()
    except StartupError as exc:
        log.error("startup failed closed: %s (exit %d)", exc, exc.code)
        return exc.code
    from app.config import settings
    from app.db import engine
    if not check_rls(engine, settings.environment):
        return EXIT_RLS
    signal.signal(signal.SIGTERM, service.request_stop)
    signal.signal(signal.SIGINT, service.request_stop)
    return service.run()


if __name__ == "__main__":
    sys.exit(main())
