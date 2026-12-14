"""PostgreSQL-backed durable queue for AURORA distributed workers."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from uuid import uuid4


@dataclass(frozen=True)
class WorkItem:
    job_id: str
    idempotency_key: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int
    lease_owner: str
    lease_until: float


class PostgresWorkQueue:
    """PostgreSQL queue using row locks, SKIP LOCKED, leases and dead letters."""

    def __init__(self, database_url: str, *, max_attempts: int = 5,
                 lease_seconds: int = 60, backoff_seconds: float = 1.0) -> None:
        if not database_url.startswith(("postgresql://", "postgres://", "postgresql+psycopg://")):
            raise ValueError("A PostgreSQL DATABASE_URL is required")
        if max_attempts < 1 or lease_seconds < 1 or backoff_seconds < 0:
            raise ValueError("invalid queue configuration")
        self.database_url = database_url.replace("postgresql+psycopg://", "postgresql://", 1)
        self.max_attempts = max_attempts
        self.lease_seconds = lease_seconds
        self.backoff_seconds = backoff_seconds
        self._initialize()

    def _connect(self):
        import psycopg
        from psycopg.rows import dict_row
        return psycopg.connect(self.database_url, row_factory=dict_row)

    def _initialize(self) -> None:
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS aurora_jobs (
                    job_id UUID PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    payload JSONB NOT NULL,
                    status TEXT NOT NULL CHECK(status IN
                        ('pending','leased','succeeded','dead')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL,
                    available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    lease_owner TEXT,
                    lease_until TIMESTAMPTZ,
                    last_error TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            conn.execute("""CREATE INDEX IF NOT EXISTS ix_aurora_jobs_ready
                ON aurora_jobs(status, available_at, created_at)""")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS aurora_dead_letters (
                    job_id UUID PRIMARY KEY REFERENCES aurora_jobs(job_id),
                    idempotency_key TEXT NOT NULL,
                    payload JSONB NOT NULL,
                    attempts INTEGER NOT NULL,
                    error TEXT NOT NULL,
                    failed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)

    def enqueue(self, payload: dict[str, Any], *,
                idempotency_key: str | None = None,
                max_attempts: int | None = None) -> str:
        if not isinstance(payload, dict):
            raise TypeError("payload must be a JSON object")
        key = idempotency_key or str(uuid4())
        attempts_limit = max_attempts if max_attempts is not None else self.max_attempts
        if attempts_limit < 1:
            raise ValueError("max_attempts must be positive")
        job_id = str(uuid4())
        with self._connect() as conn:
            row = conn.execute("""
                INSERT INTO aurora_jobs
                    (job_id,idempotency_key,payload,status,attempts,max_attempts)
                VALUES (%s,%s,%s::jsonb,'pending',0,%s)
                ON CONFLICT (idempotency_key) DO UPDATE
                    SET idempotency_key=EXCLUDED.idempotency_key
                RETURNING job_id
            """, (job_id, key, json.dumps(payload, sort_keys=True), attempts_limit)).fetchone()
        return str(row["job_id"])

    def claim(self, worker_id: str) -> WorkItem | None:
        if not worker_id.strip():
            raise ValueError("worker_id is required")
        with self._connect() as conn:
            row = conn.execute("""
                WITH expired AS (
                    UPDATE aurora_jobs
                    SET status = CASE WHEN attempts >= max_attempts THEN 'dead' ELSE 'pending' END,
                        lease_owner=NULL, lease_until=NULL,
                        last_error=CASE WHEN attempts >= max_attempts
                            THEN 'worker lease expired' ELSE last_error END,
                        updated_at=NOW()
                    WHERE status='leased' AND lease_until <= NOW()
                    RETURNING *
                ), next_job AS (
                    SELECT job_id FROM aurora_jobs
                    WHERE status='pending' AND available_at <= NOW()
                    ORDER BY created_at, job_id
                    FOR UPDATE SKIP LOCKED LIMIT 1
                )
                UPDATE aurora_jobs j
                SET status='leased', attempts=j.attempts+1, lease_owner=%s,
                    lease_until=NOW() + (%s * INTERVAL '1 second'), updated_at=NOW()
                FROM next_job n
                WHERE j.job_id=n.job_id
                RETURNING j.*
            """, (worker_id, self.lease_seconds)).fetchone()
            # Move expired jobs that exhausted retries into the dead-letter table.
            conn.execute("""
                INSERT INTO aurora_dead_letters
                    (job_id,idempotency_key,payload,attempts,error)
                SELECT job_id,idempotency_key,payload,attempts,
                       COALESCE(last_error,'worker lease expired')
                FROM aurora_jobs
                WHERE status='dead' AND last_error='worker lease expired'
                  AND job_id NOT IN (SELECT job_id FROM aurora_dead_letters)
                ON CONFLICT (job_id) DO NOTHING
            """)
        if row is None:
            return None
        return WorkItem(str(row["job_id"]), row["idempotency_key"], row["payload"],
                        row["attempts"], row["max_attempts"], worker_id,
                        row["lease_until"].timestamp())

    def acknowledge(self, job_id: str, worker_id: str) -> None:
        self._owned_update(job_id, worker_id, "succeeded", None)

    def retry(self, job_id: str, worker_id: str, error: str) -> str:
        with self._connect() as conn:
            row = conn.execute("""
                SELECT * FROM aurora_jobs
                WHERE job_id=%s AND status='leased' AND lease_owner=%s
                FOR UPDATE
            """, (job_id, worker_id)).fetchone()
            if row is None:
                raise ValueError("job lease is not owned by this worker")
            if row["attempts"] >= row["max_attempts"]:
                conn.execute("""
                    UPDATE aurora_jobs SET status='dead',lease_owner=NULL,lease_until=NULL,
                        last_error=%s,updated_at=NOW() WHERE job_id=%s
                """, (error[:2000], job_id))
                conn.execute("""
                    INSERT INTO aurora_dead_letters
                        (job_id,idempotency_key,payload,attempts,error)
                    VALUES (%s,%s,%s,%s,%s) ON CONFLICT (job_id) DO NOTHING
                """, (job_id, row["idempotency_key"], json.dumps(row["payload"]),
                      row["attempts"], error[:2000]))
                return "dead"
            delay = self.backoff_seconds * (2 ** max(0, row["attempts"] - 1))
            conn.execute("""
                UPDATE aurora_jobs SET status='pending',available_at=NOW()+(%s * INTERVAL '1 second'),
                    lease_owner=NULL,lease_until=NULL,last_error=%s,updated_at=NOW()
                WHERE job_id=%s
            """, (delay, error[:2000], job_id))
            return "pending"

    def _owned_update(self, job_id: str, worker_id: str, status: str,
                      error: str | None) -> None:
        with self._connect() as conn:
            changed = conn.execute("""
                UPDATE aurora_jobs SET status=%s,lease_owner=NULL,lease_until=NULL,
                    last_error=%s,updated_at=NOW()
                WHERE job_id=%s AND status='leased' AND lease_owner=%s
            """, (status, error, job_id, worker_id)).rowcount
            if changed != 1:
                raise ValueError("job lease is not owned by this worker")

    def status(self, job_id: str) -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT status FROM aurora_jobs WHERE job_id=%s", (job_id,)).fetchone()
        if row is None:
            raise LookupError(job_id)
        return str(row["status"])

    def dead_letters(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("""
                SELECT job_id,idempotency_key,payload,attempts,error,failed_at
                FROM aurora_dead_letters ORDER BY failed_at
            """).fetchall()
        return [dict(row) for row in rows]


class AsyncWorker:
    """Runs an async handler under a PostgreSQL queue lease."""

    def __init__(self, queue: PostgresWorkQueue, worker_id: str,
                 handler: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        self.queue, self.worker_id, self.handler = queue, worker_id, handler

    async def run_once(self) -> bool:
        item = await asyncio.to_thread(self.queue.claim, self.worker_id)
        if item is None:
            return False
        try:
            await self.handler(item.payload)
            await asyncio.to_thread(self.queue.acknowledge, item.job_id, self.worker_id)
        except Exception as exc:
            await asyncio.to_thread(self.queue.retry, item.job_id, self.worker_id,
                                    f"{type(exc).__name__}: {exc}")
        return True
