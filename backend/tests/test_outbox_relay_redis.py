"""Outbox relay against a REAL Redis (skips unless TEST_REDIS_URL is set, e.g. redis://:<password>@127.0.0.1:56379/0).

Uses the production client construction (redis_client()) and a unique stream per test: it never touches a fixed key such as
`aurora:events`. The wider real-Redis scenarios (auth, consumer groups, restart, outage, OOM, ...) are in test_redis_real.py.
"""
import os
import uuid

import pytest

from app import distributed_runtime
from app.distributed_runtime import redis_client
from app.models import OutboxEvent
from app.outbox_relay import run_relay_loop
from tests.test_enterprise_core import env  # noqa: F401
from tests.test_enterprise_increment2 import create_task


@pytest.mark.skipif(not os.getenv("TEST_REDIS_URL"), reason="requires TEST_REDIS_URL")
def test_relay_publishes_to_real_redis_stream(env, monkeypatch):
    client, ids, h, Session = env
    monkeypatch.setenv("REDIS_URL", os.environ["TEST_REDIS_URL"])
    monkeypatch.delenv("REDIS_SENTINEL_NODES", raising=False)
    monkeypatch.delenv("REDIS_TLS", raising=False)
    stream = f"aurtest:{uuid.uuid4().hex[:10]}:events"
    monkeypatch.setattr(distributed_runtime, "EVENT_STREAM", stream)
    r = redis_client()
    try:
        create_task(client, ids["a"], h["admin_a"])
        n = {"i": 0}

        def stop():
            n["i"] += 1
            return n["i"] > 2

        run_relay_loop(Session, r, stop, idle_seconds=0.01)
        entries = r.xrange(stream)
        assert [f["event_type"] for _, f in entries] == ["aurora.task.created.v1"]
        assert entries[0][1]["organization_id"] == str(ids["a"])
        with Session() as db:
            assert db.query(OutboxEvent).filter(OutboxEvent.published_at.is_(None)).count() == 0
    finally:
        r.delete(stream)
        r.close()
