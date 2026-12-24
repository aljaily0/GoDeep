"""Redis Streams consumer worker with PostgreSQL-owned job state."""
from __future__ import annotations
import json
import logging
import os
import signal
import socket
import threading
import time

from app.observability import configure_worker_logging
from app.distributed_runtime import (
    JOB_STREAM, CONSUMER_GROUP, claim_job, ensure_consumer_group,
    fail_job, finish_job, publish_outbox_once, redis_client, register_worker_heartbeat,
)

configure_worker_logging()
log = logging.getLogger("ai_business_os.distributed_worker")
STOP = False

def stop(*_):
    global STOP
    STOP = True

def start_outbox_relay(client) -> None:
    """Publish enterprise outbox_events to the Redis events stream until STOP (own DB session per batch)."""
    from app.db import SessionLocal
    from app.outbox_relay import run_relay_loop
    run_relay_loop(SessionLocal, client, lambda: STOP)

def start_integrity_jobs() -> threading.Thread | None:
    """Audit-chain verification and RLS re-check (app/integrity_jobs.py); off unless an interval is > 0."""
    from app.config import settings
    audit_s, rls_s = settings.audit_verify_interval_seconds, settings.rls_recheck_interval_seconds
    anchor_s = settings.audit_anchor_interval_seconds
    from app.config import audit_anchor_problems, integrity_job_problems
    problems = integrity_job_problems(settings) + audit_anchor_problems(settings)
    if problems:    # strict environments: a worker without the integrity jobs must not start (V6-03)
        raise RuntimeError("Worker integrity jobs are required outside development/test: " + "; ".join(problems))
    if audit_s <= 0 and rls_s <= 0 and anchor_s <= 0:
        return None
    from app.db import SessionLocal, engine
    from app.integrity_jobs import run_integrity_jobs
    t = threading.Thread(target=run_integrity_jobs, args=(SessionLocal, engine, lambda: STOP),
                         kwargs={"audit_interval": audit_s, "rls_interval": rls_s, "anchor_interval": anchor_s},
                         name="integrity-jobs", daemon=True)
    t.start()
    return t

def handle(kind: str, payload: dict) -> None:
    # Explicit allowlist. Add domain handlers here; unknown kinds fail closed.
    if kind == "ops.noop":
        return
    raise ValueError(f"unsupported_job_kind:{kind}")

def main():
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    worker_id = os.getenv("WORKER_ID", socket.gethostname())
    metrics_port = os.getenv("AURORA_WORKER_METRICS_PORT")   # off unless set: exposes the relay counters (app/metrics.py)
    if metrics_port:
        from prometheus_client import start_http_server
        start_http_server(int(metrics_port))
    client = redis_client()
    ensure_consumer_group(client)
    relay = threading.Thread(target=start_outbox_relay, args=(client,), name="outbox-relay", daemon=True)
    relay.start()
    integrity = start_integrity_jobs()
    log.info("Distributed worker started worker_id=%s stream=%s", worker_id, JOB_STREAM)
    def process_entries(entries):
        for message_id, fields in entries:
            data = json.loads(fields["payload"])
            job = claim_job(data["job_id"], worker_id)
            if job is None:
                client.xack(JOB_STREAM, CONSUMER_GROUP, message_id)
                continue
            try:
                handle(job.kind, job.payload)
                if not finish_job(job.job_id, worker_id):
                    raise RuntimeError("job_lease_lost_before_ack")
                client.xack(JOB_STREAM, CONSUMER_GROUP, message_id)
            except Exception as exc:
                fail_job(job, worker_id, f"{type(exc).__name__}: {exc}")
                client.xack(JOB_STREAM, CONSUMER_GROUP, message_id)

    while not STOP:
        try:
            register_worker_heartbeat(worker_id, "distributed-worker", client=client)
            publish_outbox_once(client)
            reclaimed = client.xautoclaim(
                JOB_STREAM, CONSUMER_GROUP, worker_id,
                min_idle_time=120000, start_id="0-0", count=10
            )
            if len(reclaimed) > 1 and reclaimed[1]:
                process_entries(reclaimed[1])
            messages = client.xreadgroup(
                CONSUMER_GROUP, worker_id, {JOB_STREAM: ">"}, count=10, block=3000
            )
            for _stream, entries in messages:
                process_entries(entries)
        except Exception:
            log.exception("Distributed worker iteration failed")
            time.sleep(3)
    relay.join(timeout=10)
    if integrity is not None:
        integrity.join(timeout=10)
    log.info("Distributed worker stopped")

if __name__ == "__main__":
    main()
