"""Expose Redis worker heartbeats as Prometheus gauges."""
import json
import logging
import os
import signal
import threading
import time
from prometheus_client import Counter, Gauge, start_http_server
from app.distributed_runtime import redis_client

log = logging.getLogger("ai_business_os.worker_metrics_exporter")
EXPORTER_ERRORS = Counter("aurora_worker_exporter_errors_total", "Failed collection passes (Redis unreachable etc.)")
EXPORTER_REDIS_UP = Gauge("aurora_worker_exporter_redis_up", "1 when the last collection pass read Redis successfully")
WORKER_LAST_SEEN = Gauge(
    "aurora_worker_last_seen_timestamp_seconds",
    "Unix timestamp of the last heartbeat", ["worker_id", "role", "host"]
)
WORKER_UP = Gauge("aurora_worker_up", "Whether a worker heartbeat is fresh",
                  ["worker_id", "role", "host"])

def collect(client):
    WORKER_LAST_SEEN.clear()
    WORKER_UP.clear()
    now = time.time()
    workers = client.hgetall("aurora:workers")
    for raw in workers.values():
        try:
            item = json.loads(raw)
            labels = (item["worker_id"], item["role"], item["host"])
            last_seen = float(item["last_seen"])
            WORKER_LAST_SEEN.labels(*labels).set(last_seen)
            WORKER_UP.labels(*labels).set(1 if now - last_seen < 60 else 0)
        except (KeyError, TypeError, ValueError):
            continue

def install_stop_handlers(stop: threading.Event) -> None:
    """SIGTERM/SIGINT end the loop. Needed in a container: as PID 1 the process has no default SIGTERM action, so
    without a handler `docker stop` waits the whole grace period and then SIGKILLs it (exit 137)."""
    def _stop(signum, _frame):
        log.info("stop signal %s received", signum)
        stop.set()
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

def main(stop: threading.Event | None = None):
    if stop is None:
        stop = threading.Event()
        install_stop_handlers(stop)
    client = redis_client()
    start_http_server(int(os.getenv("WORKER_METRICS_PORT", "9200")))
    while not stop.is_set():
        try:
            collect(client)
            EXPORTER_REDIS_UP.set(1)
        except Exception:
            EXPORTER_ERRORS.inc()
            EXPORTER_REDIS_UP.set(0)
            log.exception("Worker heartbeat collection failed")
        stop.wait(5)

if __name__ == "__main__":
    main()
