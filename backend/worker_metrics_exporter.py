"""Expose Redis worker heartbeats as Prometheus gauges."""
import json
import os
import time
from prometheus_client import Gauge, start_http_server
from app.distributed_runtime import redis_client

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

def main():
    client = redis_client()
    start_http_server(int(os.getenv("WORKER_METRICS_PORT", "9200")))
    while True:
        try:
            collect(client)
        except Exception:
            pass
        time.sleep(5)

if __name__ == "__main__":
    main()
