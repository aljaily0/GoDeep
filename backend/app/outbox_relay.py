"""Outbox relay loop: publishes `outbox_events` to Redis Streams with exponential backoff and graceful stop.

Delivery is at-least-once (see enterprise_core.relay_outbox_events_once); several relays may run concurrently
(FOR UPDATE SKIP LOCKED). The loop is transport-agnostic so it can be tested with a fake Redis.
"""
from __future__ import annotations

import logging
import time
from typing import Callable

from app.enterprise_core import relay_outbox_events_once
from app.metrics import OUTBOX_RELAY_LAST_SUCCESS, OUTBOX_RELAY_LOOP_FAILURES
from app.rls_system import mark_system

log = logging.getLogger("ai_business_os.outbox_relay")


def run_relay_loop(session_factory: Callable, redis_client, should_stop: Callable[[], bool], *,
                   idle_seconds: float = 1.0, max_backoff: float = 30.0, batch: int = 100,
                   sleep: Callable[[float], None] | None = None) -> None:
    """Loop until should_stop(). A full batch loops immediately, an empty one idles, an error backs off
    exponentially (1s, 2s, 4s ... capped at max_backoff) and resets after the next success."""
    def default_sleep(seconds: float) -> None:  # interruptible so shutdown is prompt
        end = time.monotonic() + seconds
        while not should_stop() and time.monotonic() < end:
            time.sleep(min(0.25, max(0.0, end - time.monotonic())))

    sleep = sleep or default_sleep
    failures = 0
    while not should_stop():
        db = session_factory()
        try:
            mark_system(db, "outbox_relay")     # relays every tenant's rows: explicit system scope (docs/01-architecture/data-architecture/STRICT_RLS.md)
            sent = relay_outbox_events_once(db, redis_client, limit=batch)
            failures = 0
            OUTBOX_RELAY_LAST_SUCCESS.set_to_current_time()
            if sent >= batch:
                continue
            delay = idle_seconds
        except Exception:
            db.rollback()
            failures += 1
            OUTBOX_RELAY_LOOP_FAILURES.inc()
            delay = min(max_backoff, 2 ** (failures - 1))
            log.exception("Outbox relay failed (attempt %s); backing off %.1fs", failures, delay)
        finally:
            db.close()
        sleep(delay)
