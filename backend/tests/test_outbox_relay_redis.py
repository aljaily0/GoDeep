"""Outbox relay against a REAL Redis (skips unless TEST_REDIS_URL is set, e.g. redis://localhost:56379/0)."""
import os

import pytest

from app.models import OutboxEvent
from app.outbox_relay import run_relay_loop
from tests.test_enterprise_core import env  # noqa: F401
from tests.test_enterprise_increment2 import create_task


@pytest.mark.skipif(not os.getenv("TEST_REDIS_URL"), reason="requires TEST_REDIS_URL")
def test_relay_publishes_to_real_redis_stream(env):
    import redis
    client, ids, h, Session = env
    r = redis.Redis.from_url(os.environ["TEST_REDIS_URL"], decode_responses=True)
    stream = "aurora:events"
    r.delete(stream)
    create_task(client, ids["a"], h["admin_a"])
    n = {"i": 0}

    def stop():
        n["i"] += 1
        return n["i"] > 2

    run_relay_loop(Session, r, stop, idle_seconds=0.01)
    entries = r.xrange(stream)
    assert [f["event_type"] for _, f in entries] == ["aurora.task.created.v1"]
    assert entries[0][1]["organization_id"] == str(ids["a"])
    db = Session()
    assert db.query(OutboxEvent).filter(OutboxEvent.published_at.is_(None)).count() == 0
    db.close()
    r.delete(stream)
