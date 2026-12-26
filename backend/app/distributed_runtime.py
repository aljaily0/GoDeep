"""Distributed runtime: PostgreSQL source of truth + Redis Streams transport.

PostgreSQL owns durable job state and the transactional outbox. Redis Streams
is the delivery/event transport; consumers must be idempotent because delivery
is at-least-once, not exactly-once.
"""
from __future__ import annotations

import json
import os
import socket
import time
from dataclasses import dataclass
from typing import Any, Callable


JOB_STREAM = os.getenv("JOB_STREAM", "aurora:jobs")
EVENT_STREAM = os.getenv("EVENT_STREAM", "aurora:events")
CONSUMER_GROUP = os.getenv("JOB_CONSUMER_GROUP", "aurora-workers")

@dataclass(frozen=True)
class ClaimedJob:
    job_id: str
    kind: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int

def database_connection():
    import psycopg
    from psycopg.rows import dict_row
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://", 1)
    return psycopg.connect(url, row_factory=dict_row)

def _redis_tls_kwargs() -> dict[str, Any]:
    """Opt-in TLS settings for Redis / Sentinel connections (default OFF, nothing changes).

    Read here on purpose (to be moved to config.py later). Environment:
      REDIS_TLS                 1/true/yes/on enables TLS for every Redis and Sentinel connection
      REDIS_TLS_CA_FILE         CA bundle that signed the server certificates (required when REDIS_TLS is on)
      REDIS_TLS_CERT_FILE       optional client certificate (mTLS); needs REDIS_TLS_KEY_FILE
      REDIS_TLS_KEY_FILE        optional client key
      REDIS_TLS_CHECK_HOSTNAME  default true; the server certificate must name the host we connect to
    Fail closed: a missing CA file, an incomplete client cert/key pair or an unreadable file raises, there is no
    fallback to plaintext or to an unverified connection.
    """
    if os.getenv("REDIS_TLS", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return {}
    ca = os.getenv("REDIS_TLS_CA_FILE", "").strip()
    if not ca or not os.path.isfile(ca):
        raise ValueError("REDIS_TLS is enabled but REDIS_TLS_CA_FILE is not set or the file does not exist")
    cert = os.getenv("REDIS_TLS_CERT_FILE", "").strip()
    key = os.getenv("REDIS_TLS_KEY_FILE", "").strip()
    if bool(cert) != bool(key):
        raise ValueError("REDIS_TLS_CERT_FILE and REDIS_TLS_KEY_FILE must be set together")
    for path in (cert, key):
        if path and not os.path.isfile(path):
            raise ValueError(f"Redis TLS client file does not exist: {path}")
    check_hostname = os.getenv("REDIS_TLS_CHECK_HOSTNAME", "true").strip().lower() not in {"0", "false", "no", "off"}
    kwargs: dict[str, Any] = {
        "ssl": True,
        "ssl_ca_certs": ca,
        "ssl_cert_reqs": "required",
        "ssl_check_hostname": check_hostname,
    }
    if cert:
        kwargs["ssl_certfile"] = cert
        kwargs["ssl_keyfile"] = key
    return kwargs


DEFAULT_REDIS_MAX_CONNECTIONS = 50


def _redis_max_connections() -> int:
    """Client-side connection-pool cap (REDIS_MAX_CONNECTIONS, default 50). redis-py's default pool is unbounded, so a connection
    leak in one process would exhaust the server's `maxclients` for every other service; with a cap the leaking process fails
    immediately with a clear client-side ConnectionError("Too many connections"). Invalid values fail closed."""
    raw = os.getenv("REDIS_MAX_CONNECTIONS", "").strip()
    if not raw:
        return DEFAULT_REDIS_MAX_CONNECTIONS
    if not raw.isdigit() or int(raw) < 1:
        raise ValueError("REDIS_MAX_CONNECTIONS must be a positive integer")
    return int(raw)


def redis_client():
    """Create a Redis client using either a URL or Redis Sentinel discovery.

    Sentinel mode is enabled when REDIS_SENTINEL_NODES is non-empty. Nodes
    are comma-separated host:port pairs; the master name defaults to
    ``aurora-redis``. Passwords are supplied separately so they need not be
    embedded in Sentinel URLs.
    """
    sentinel_nodes = os.getenv("REDIS_SENTINEL_NODES", "").strip()
    tls = _redis_tls_kwargs()
    common = {
        "decode_responses": True,
        "socket_connect_timeout": 3,
        "socket_timeout": 5,
        "health_check_interval": 30,
        "max_connections": _redis_max_connections(),
    }
    if sentinel_nodes:
        nodes = []
        for item in sentinel_nodes.split(","):
            host, separator, port = item.strip().rpartition(":")
            if not separator or not host or not port.isdigit():
                raise ValueError(f"invalid Redis Sentinel node: {item!r}")
            nodes.append((host, int(port)))
        from redis.sentinel import Sentinel
        sentinel = Sentinel(
            nodes,
            socket_timeout=5,
            sentinel_kwargs={"password": os.getenv("REDIS_SENTINEL_PASSWORD") or None, **tls},
            **tls,
        )
        master = sentinel.master_for(
            os.getenv("REDIS_SENTINEL_MASTER", "aurora-redis"),
            password=os.getenv("REDIS_PASSWORD") or None,
            **common,
            **tls,
        )
        return master
    from redis import Redis
    url = os.getenv("REDIS_URL", "redis://redis:6379/0")
    if tls and url.startswith("redis://"):
        url = "rediss://" + url[len("redis://"):]
    return Redis.from_url(url, **common, **tls)

def enqueue_job(kind: str, payload: dict[str, Any], idempotency_key: str,
                *, max_attempts: int = 5) -> str:
    if not kind or not idempotency_key or not isinstance(payload, dict):
        raise ValueError("kind, idempotency_key and object payload are required")
    with database_connection() as conn:
        row = conn.execute("""
            INSERT INTO distributed_jobs
                (kind, payload, idempotency_key, status, attempts, max_attempts)
            VALUES (%s, %s::jsonb, %s, 'pending', 0, %s)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING job_id
        """, (kind, json.dumps(payload), idempotency_key, max_attempts)).fetchone()
        if row:
            job_id = str(row["job_id"])
            conn.execute("""
                INSERT INTO distributed_outbox(job_id, stream_name, payload)
                VALUES (%s, %s, %s::jsonb)
            """, (job_id, JOB_STREAM, json.dumps({"job_id": job_id, "kind": kind})))
        else:
            existing = conn.execute(
                "SELECT job_id FROM distributed_jobs WHERE idempotency_key=%s",
                (idempotency_key,)).fetchone()
            job_id = str(existing["job_id"])
    return job_id

def publish_outbox_once(client, limit: int = 100) -> int:
    published = 0
    # Keep DB transaction around the outbox rows. A crash after XADD but before
    # commit may duplicate a stream entry; job state/idempotency absorbs it.
    with database_connection() as conn:
        rows = conn.execute("""
            SELECT id, job_id, stream_name, payload
            FROM distributed_outbox
            WHERE published_at IS NULL
              AND EXISTS (
                SELECT 1 FROM distributed_jobs j
                WHERE j.job_id=distributed_outbox.job_id
                  AND j.available_at <= NOW()
              )
            ORDER BY id
            FOR UPDATE SKIP LOCKED
            LIMIT %s
        """, (limit,)).fetchall()
        for row in rows:
            client.xadd(row["stream_name"], {"payload": json.dumps(row["payload"])})
            conn.execute("UPDATE distributed_outbox SET published_at=NOW() WHERE id=%s",
                         (row["id"],))
            published += 1
    return published

def ensure_consumer_group(client, stream: str = JOB_STREAM,
                          group: str = CONSUMER_GROUP) -> None:
    try:
        client.xgroup_create(stream, group, id="0", mkstream=True)
    except Exception as exc:
        if "BUSYGROUP" not in str(exc):
            raise

def claim_job(job_id: str, worker_id: str) -> ClaimedJob | None:
    with database_connection() as conn:
        row = conn.execute("""
            UPDATE distributed_jobs
            SET status='running', lease_owner=%s,
                lease_until=NOW() + (INTERVAL '1 second' * 120),
                attempts=attempts+1, updated_at=NOW()
            WHERE job_id=%s AND (
                (status='pending' AND available_at <= NOW())
                OR (status='running' AND lease_until < NOW())
            )
            RETURNING job_id, kind, payload, attempts, max_attempts
        """, (worker_id, job_id)).fetchone()
    if not row:
        return None
    return ClaimedJob(str(row["job_id"]), row["kind"], row["payload"],
                      row["attempts"], row["max_attempts"])

def finish_job(job_id: str, worker_id: str) -> bool:
    with database_connection() as conn:
        changed = conn.execute("""
            UPDATE distributed_jobs SET status='succeeded',
                lease_owner=NULL, lease_until=NULL, updated_at=NOW()
            WHERE job_id=%s AND status='running' AND lease_owner=%s
        """, (job_id, worker_id)).rowcount
    return changed == 1

def fail_job(job: ClaimedJob, worker_id: str, error: str) -> str:
    with database_connection() as conn:
        if job.attempts >= job.max_attempts:
            conn.execute("""
                UPDATE distributed_jobs SET status='dead', last_error=%s,
                    lease_owner=NULL, lease_until=NULL, updated_at=NOW()
                WHERE job_id=%s AND lease_owner=%s
            """, (error[:2000], job.job_id, worker_id))
            return "dead"
        delay = min(3600, 2 ** min(job.attempts, 10))
        changed = conn.execute("""
            UPDATE distributed_jobs SET status='pending', last_error=%s,
                available_at=NOW() + (%s * INTERVAL '1 second'),
                lease_owner=NULL, lease_until=NULL, updated_at=NOW()
            WHERE job_id=%s AND lease_owner=%s
        """, (error[:2000], delay, job.job_id, worker_id)).rowcount
        if changed == 1:
            conn.execute("""
                INSERT INTO distributed_outbox(job_id, stream_name, payload)
                VALUES (%s, %s, %s::jsonb)
            """, (job.job_id, JOB_STREAM,
                  json.dumps({"job_id": job.job_id, "kind": job.kind})))
    return "pending"

def register_worker_heartbeat(worker_id: str, role: str = "worker",
                              *, client=None, ttl_seconds: int = 60) -> None:
    client = client or redis_client()
    client.hset("aurora:workers", worker_id, json.dumps({
        "worker_id": worker_id, "role": role, "host": socket.gethostname(),
        "last_seen": time.time(),
    }))
    client.expire("aurora:workers", ttl_seconds * 3)

def publish_event(event_type: str, payload: dict[str, Any],
                  *, client=None) -> str:
    client = client or redis_client()
    return client.xadd(EVENT_STREAM, {
        "event_type": event_type,
        "payload": json.dumps(payload, ensure_ascii=False, default=str),
        "occurred_at": str(time.time()),
        "source": socket.gethostname(),
    })

class PostgresAdvisoryLock:
    """Session-scoped PostgreSQL advisory lock; connection must remain open."""
    def __init__(self, key: str):
        self.key = key
        self.conn = None

    def acquire(self) -> bool:
        if self.conn is not None:
            try:
                self.conn.execute("SELECT 1")
                return True
            except Exception:
                try:
                    self.conn.close()
                finally:
                    self.conn = None
        self.conn = database_connection()
        acquired = self.conn.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS acquired",
            (self.key,)).fetchone()["acquired"]
        if not acquired:
            self.conn.close()
            self.conn = None
        return bool(acquired)

    def release(self) -> None:
        if self.conn is not None:
            try:
                self.conn.execute(
                    "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
                    (self.key,))
            finally:
                self.conn.close()
                self.conn = None

class LeaderElector:
    """Single-leader loop backed by a session-level advisory lock."""
    def __init__(self, name: str, on_leader: Callable[[], None],
                 interval_seconds: float = 5):
        self.lock = PostgresAdvisoryLock("leader:" + name)
        self.on_leader = on_leader
        self.interval_seconds = interval_seconds

    def run(self, should_stop: Callable[[], bool]) -> None:
        while not should_stop():
            try:
                if self.lock.acquire():
                    self.on_leader()
                    time.sleep(self.interval_seconds)
                else:
                    time.sleep(self.interval_seconds)
            except Exception:
                self.lock.release()
                time.sleep(self.interval_seconds)
        self.lock.release()

from app.resilience import CircuitBreaker
