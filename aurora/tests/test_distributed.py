import os
import asyncio
import uuid
import pytest

from aurora.distributed import AsyncWorker, PostgresWorkQueue

DATABASE_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="requires a disposable PostgreSQL TEST_DATABASE_URL")


@pytest.fixture
def queue():
    instance = PostgresWorkQueue(DATABASE_URL, max_attempts=2, lease_seconds=2, backoff_seconds=0)
    with instance._connect() as conn:
        conn.execute("TRUNCATE aurora_dead_letters, aurora_jobs CASCADE")
    return instance


def test_enqueue_is_idempotent_and_claim_is_exclusive(queue):
    key = "same-" + str(uuid.uuid4())
    first = queue.enqueue({"task": "compile"}, idempotency_key=key)
    second = queue.enqueue({"task": "compile"}, idempotency_key=key)
    assert first == second
    claimed = queue.claim("worker-a")
    assert claimed is not None and claimed.job_id == first
    assert queue.claim("worker-b") is None
    queue.acknowledge(first, "worker-a")
    assert queue.status(first) == "succeeded"


def test_retry_then_dead_letter(queue):
    job = queue.enqueue({"task": "fail"}, idempotency_key=str(uuid.uuid4()), max_attempts=1)
    item = queue.claim("worker-a")
    assert item is not None
    assert queue.retry(job, "worker-a", "permanent failure") == "dead"
    assert queue.status(job) == "dead"
    assert queue.dead_letters()[0]["error"] == "permanent failure"


def test_worker_acknowledges_success(queue):
    job = queue.enqueue({"value": 7}, idempotency_key=str(uuid.uuid4()))
    seen = []
    async def handler(payload):
        seen.append(payload["value"])
    worker = AsyncWorker(queue, "worker-1", handler)
    assert asyncio.run(worker.run_once()) is True
    assert seen == [7]
    assert queue.status(job) == "succeeded"


def test_worker_retries_handler_failure(queue):
    job = queue.enqueue({"value": 1}, idempotency_key=str(uuid.uuid4()), max_attempts=1)
    async def handler(payload):
        raise RuntimeError("boom")
    worker = AsyncWorker(queue, "worker-1", handler)
    assert asyncio.run(worker.run_once()) is True
    assert queue.status(job) == "dead"


def test_postgres_queue_rejects_non_postgres_url():
    with pytest.raises(ValueError):
        PostgresWorkQueue("sqlite:///forbidden.db")
