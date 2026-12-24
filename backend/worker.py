"""Standalone polling worker for scheduled overdue-task notifications.

Run from backend/: python -m worker
This is intentionally a lightweight single-worker process, not a durable queue.
"""
import logging
import os
import signal
import time

from app.api import process_overdue_notifications
from app.observability import configure_worker_logging
from app.distributed_runtime import PostgresAdvisoryLock, register_worker_heartbeat, redis_client

configure_worker_logging()
log = logging.getLogger("ai_business_os.worker")


def main() -> None:
    interval = max(10, int(os.getenv("OVERDUE_SWEEP_INTERVAL_SECONDS", "60")))
    stopping = False

    def stop(*_args):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, stop)

    worker_id = os.getenv("WORKER_ID", __import__("socket").gethostname())
    leader_lock = PostgresAdvisoryLock("leader:overdue-notification-scheduler")
    try:
        redis = redis_client()
    except Exception:
        redis = None
        log.exception("Redis heartbeat registration unavailable")
    log.info("Overdue notification worker started worker_id=%s interval=%ss", worker_id, interval)
    while not stopping:
        try:
            if redis is not None:
                register_worker_heartbeat(worker_id, "overdue-notification-worker", client=redis)
            if leader_lock.acquire():
                created = process_overdue_notifications()
                log.info("Leader sweep completed; notifications_created=%s", created)
            else:
                log.debug("Worker is standby; another replica owns overdue scheduler leadership")
        except Exception:
            leader_lock.release()
            log.exception("Overdue worker iteration failed")
        # Sleep in short slices to respond promptly to termination signals.
        for _ in range(interval):
            if stopping:
                break
            time.sleep(1)
    leader_lock.release()
    log.info("Overdue notification worker stopped")


if __name__ == "__main__":
    main()
