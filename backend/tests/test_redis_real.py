"""REAL Redis integration and failure validation (Phase 7, WP2).

"A Redis mock is not a real Redis integration": every test here talks to a REAL Redis server through the production client
construction (`distributed_runtime.redis_client()`), never to FakeStreamRedis. The module skips cleanly unless TEST_REDIS_URL is set.

Environment (a dedicated, disposable test server; never point it at a shared or production Redis):
  TEST_REDIS_URL         redis://:<password>@127.0.0.1:<port>/0 of the isolated test server
  TEST_REDIS_CONTAINER   docker container name of that server (must start with "aurora-test-redis"); the failure-injection tests
                         (stop / pause / restart) skip without it. Only that one container is ever touched.
  AURORA_REDIS_TEST_METRICS  optional file; every measurement is appended to it as JSON lines (also printed with -s)

Isolation: every test gets a unique key/stream namespace (`aurtest:<uuid>`), patches the module-level stream constants to it and
deletes only its own keys. Tests that change server state (CONFIG SET, memory fill, container stop/pause/restart) restore it in
`finally`.  PostgreSQL-specific behaviour is not covered here (the SQLite parameter of the `env` fixture is used).
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from urllib.parse import quote, urlsplit, urlunsplit

import pytest
from sqlalchemy import select

from app import distributed_runtime
from app.distributed_runtime import ensure_consumer_group, redis_client, register_worker_heartbeat
from app.enterprise_core import _is_transient_publish_error, relay_outbox_events_once
from app.event_consumer import EventConsumer
from app.models import OutboxEvent, ProcessedEvent
from app.outbox_relay import run_relay_loop
from tests.event_helpers import make_event
from tests.test_enterprise_core import env  # noqa: F401  (fixture; the PostgreSQL parameter is deselected by -k "not postgres")

TEST_URL = os.getenv("TEST_REDIS_URL", "")
CONTAINER = os.getenv("TEST_REDIS_CONTAINER", "")
TYPE = "aurora.task.started.v1"

pytestmark = pytest.mark.skipif(not TEST_URL, reason="requires TEST_REDIS_URL (isolated real Redis test server)")


# ---- infrastructure helpers ----------------------------------------------------------------------------------------------
def record(name: str, **values) -> None:
    line = json.dumps({"measure": name, **values}, default=str)
    print(f"[redis-measure] {line}")
    path = os.getenv("AURORA_REDIS_TEST_METRICS")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def _docker(*args: str, timeout: int = 170) -> subprocess.CompletedProcess:
    if not CONTAINER.startswith("aurora-test-redis"):
        raise RuntimeError("refusing to touch a container that is not aurora-test-redis*")
    return subprocess.run(["docker", *args, CONTAINER], capture_output=True, text=True, timeout=timeout)


def _fresh_ping_ok() -> bool:
    import redis
    try:
        c = redis.Redis.from_url(TEST_URL, socket_connect_timeout=2, socket_timeout=2)
        try:
            return bool(c.ping())
        finally:
            c.close()
    except Exception:
        return False


def _wait_ready(limit: float = 90.0) -> float:
    start = time.monotonic()
    while time.monotonic() - start < limit:
        if _fresh_ping_ok():
            return time.monotonic() - start
        time.sleep(0.2)
    raise AssertionError(f"Redis not ready after {limit}s")


@pytest.fixture
def docker_control():
    """Failure injection on the ONE test container; always restores it (unpause + start) afterwards."""
    if not CONTAINER:
        pytest.skip("requires TEST_REDIS_CONTAINER (name of the isolated redis test container)")
    if not CONTAINER.startswith("aurora-test-redis"):
        pytest.skip("TEST_REDIS_CONTAINER must start with aurora-test-redis")
    try:
        _docker("version", timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        pytest.skip("docker is not available")
    host = urlsplit(TEST_URL).hostname
    if host not in ("127.0.0.1", "localhost", "::1"):
        pytest.skip("failure injection only against a local test server")
    yield _docker
    try:
        _docker("unpause", timeout=120)
    except Exception:
        pass
    try:
        _docker("start", timeout=120)
    except Exception:
        pass
    _wait_ready()


@pytest.fixture
def ns():
    return f"aurtest:{uuid.uuid4().hex[:10]}"


@pytest.fixture
def rc(monkeypatch, ns):
    """The production client (redis_client()), pointed at the test server."""
    monkeypatch.setenv("REDIS_URL", TEST_URL)
    for var in ("REDIS_SENTINEL_NODES", "REDIS_TLS"):
        monkeypatch.delenv(var, raising=False)
    client = redis_client()
    yield client
    try:
        keys = list(client.scan_iter(f"{ns}*"))
        if keys:
            client.delete(*keys)
    except Exception:
        pass
    client.close()


@pytest.fixture
def streams(monkeypatch, ns):
    """Unique stream names; the module-level constants are patched so the relay loop and consumers use them."""
    stream = f"{ns}:events"
    monkeypatch.setattr(distributed_runtime, "EVENT_STREAM", stream)
    monkeypatch.setattr(distributed_runtime, "JOB_STREAM", f"{ns}:jobs")
    return stream


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, db, envelope):
        self.calls.append(envelope.event_id)


def consumer(Session, rc, stream, ns, handler, **kw):
    kw.setdefault("claim_min_idle_ms", 0)
    return EventConsumer(rc, Session, name="real-redis-test", handlers={TYPE: handler}, stream=stream, group=f"{ns}:g", **kw)


def outbox_state(Session, row_id):
    with Session() as db:
        row = db.get(OutboxEvent, row_id)
        return {"published": row.published_at is not None, "attempts": row.attempts, "dead": row.dead_lettered_at is not None}


def new_event(Session, org, aggregate_id):
    with Session() as db:
        return make_event(db, org, aggregate_id=aggregate_id).id


def relay_once(Session, rc, stream):
    with Session() as db:
        return relay_outbox_events_once(db, rc, stream=stream)


def inbox_count(Session):
    with Session() as db:
        return len(db.execute(select(ProcessedEvent)).scalars().all())


# ---- a. authentication ---------------------------------------------------------------------------------------------------
def test_a_auth_wrong_password_fails_right_password_works(monkeypatch, rc):
    import redis
    parts = urlsplit(TEST_URL)
    if not parts.password:
        pytest.skip("TEST_REDIS_URL carries no password")
    assert rc.ping() is True                                   # right password through the production client
    host = parts.hostname + (f":{parts.port}" if parts.port else "")
    for label, netloc in (("wrong", f":{quote('definitely-wrong-password')}@{host}"), ("missing", host)):
        monkeypatch.setenv("REDIS_URL", urlunsplit((parts.scheme, netloc, parts.path, "", "")))
        bad = redis_client()
        t0 = time.monotonic()
        with pytest.raises(redis.exceptions.AuthenticationError) as info:
            bad.ping()
        elapsed = time.monotonic() - t0
        record("auth_failure", case=label, seconds=round(elapsed, 3), error=type(info.value).__name__)
        assert elapsed < 10
        # the relay classifies a credential error as TRANSIENT: good events are never dead-lettered because of a rotation
        assert _is_transient_publish_error(info.value)
        assert TEST_URL.split("@")[0].split(":")[-1] not in str(info.value)    # the secret is not echoed in the error text
        bad.close()


# ---- b. relay XADD -> real consumer XREADGROUP -> inbox/cursor -> ack after commit ---------------------------------------
def test_b_relay_to_real_consumer_end_to_end(env, rc, ns, streams):
    client, ids, h, Session = env
    row_ids = [new_event(Session, ids["a"], i) for i in (1, 2, 3)]
    stop = {"n": 0}

    def should_stop():
        stop["n"] += 1
        return stop["n"] > 2

    run_relay_loop(Session, rc, should_stop, idle_seconds=0.01)          # the real loop, real XADD (module constant patched)
    assert rc.xlen(streams) == 3
    assert all(outbox_state(Session, r)["published"] for r in row_ids)
    entries = rc.xrange(streams)
    assert {f["event_type"] for _, f in entries} == {TYPE}
    assert {f["organization_id"] for _, f in entries} == {str(ids["a"])}
    assert {f["event_id"] for _, f in entries} == set(row_ids)           # round trip through the real server, decode_responses=True

    handler = Recorder()
    c = consumer(Session, rc, streams, ns, handler)
    assert c.run_once() == {"processed": 3}
    assert sorted(handler.calls) == sorted(row_ids)
    assert inbox_count(Session) == 3                                      # inbox rows committed ...
    assert rc.xpending(streams, c.group)["pending"] == 0                  # ... and only then acknowledged
    # nothing left: a second pass delivers nothing new
    assert c.run_once() == {}


def test_b2_ack_happens_after_commit_handler_failure_stays_pending(env, rc, ns, streams):
    client, ids, h, Session = env
    new_event(Session, ids["a"], 1)
    assert relay_once(Session, rc, streams) == 1

    def boom(db, envelope):
        raise RuntimeError("handler failed")

    c = consumer(Session, rc, streams, ns, boom)
    assert c.run_once() == {"failed": 1}
    assert inbox_count(Session) == 0                                      # rolled back together with the handler
    assert rc.xpending(streams, c.group)["pending"] == 1                  # NOT acknowledged: stays pending for redelivery


# ---- c. XAUTOCLAIM reclaim after a consumer crash ------------------------------------------------------------------------
def test_c_xautoclaim_reclaims_pending_message_of_crashed_consumer(env, rc, ns, streams):
    client, ids, h, Session = env
    row_id = new_event(Session, ids["a"], 1)
    assert relay_once(Session, rc, streams) == 1
    crashed = consumer(Session, rc, streams, ns, Recorder(), consumer_id="crashed-consumer")
    crashed.ensure_group()
    got = rc.xreadgroup(crashed.group, "crashed-consumer", {streams: ">"}, count=10)       # delivered, then the process "dies": no ack
    assert len(got[0][1]) == 1
    assert rc.xpending(streams, crashed.group)["pending"] == 1

    handler = Recorder()
    slow = consumer(Session, rc, streams, ns, handler, consumer_id="survivor", claim_min_idle_ms=60_000)
    assert slow.run_once() == {}                                          # not idle long enough: must NOT steal an in-flight message
    time.sleep(0.45)
    survivor = consumer(Session, rc, streams, ns, handler, consumer_id="survivor", claim_min_idle_ms=300)
    t0 = time.monotonic()
    assert survivor.run_once() == {"processed": 1}                        # real XAUTOCLAIM
    record("xautoclaim_reclaim", seconds=round(time.monotonic() - t0, 3))
    assert handler.calls == [row_id]
    assert rc.xpending(streams, survivor.group)["pending"] == 0
    assert inbox_count(Session) == 1


def test_c2_delivery_count_increments_on_reclaim(env, rc, ns, streams):
    client, ids, h, Session = env
    new_event(Session, ids["a"], 1)
    relay_once(Session, rc, streams)
    group = f"{ns}:g"
    ensure_consumer_group(rc, streams, group)
    rc.xreadgroup(group, "c1", {streams: ">"}, count=1)
    time.sleep(0.2)
    claimed = rc.xautoclaim(streams, group, "c2", min_idle_time=100, start_id="0-0", count=10)
    assert len(claimed[1]) == 1
    detail = rc.xpending_range(streams, group, "-", "+", 10)
    assert detail[0]["consumer"] == "c2" and detail[0]["times_delivered"] == 2


# ---- d. BUSYGROUP ---------------------------------------------------------------------------------------------------------
def test_d_busygroup_is_tolerated_and_group_state_is_kept(env, rc, ns, streams):
    import redis
    client, ids, h, Session = env
    new_event(Session, ids["a"], 1)
    relay_once(Session, rc, streams)
    group = f"{ns}:g"
    rc.xgroup_create(streams, group, id="0", mkstream=True)
    with pytest.raises(redis.exceptions.ResponseError, match="BUSYGROUP"):                  # the real server's answer
        rc.xgroup_create(streams, group, id="0", mkstream=True)
    rc.xreadgroup(group, "c1", {streams: ">"}, count=1)                                      # one pending entry
    c = consumer(Session, rc, streams, ns, Recorder())
    for _ in range(3):
        c.ensure_group()                                                                     # event consumer: swallows BUSYGROUP only
        ensure_consumer_group(rc, streams, group)                                            # job-runtime helper: same contract
    assert rc.xpending(streams, group)["pending"] == 1                                       # repeated ensure never resets the group
    assert [g["name"] for g in rc.xinfo_groups(streams)] == [group]


# ---- e. Redis restart: group + pending survive (AOF); client reconnects --------------------------------------------------
def test_e_restart_keeps_group_and_pending_and_client_reconnects(env, rc, ns, streams, docker_control):
    client, ids, h, Session = env
    row_ids = [new_event(Session, ids["a"], i) for i in (1, 2, 3)]
    assert relay_once(Session, rc, streams) == 3
    group = f"{ns}:g"
    ensure_consumer_group(rc, streams, group)
    rc.xreadgroup(group, "doomed", {streams: ">"}, count=2)                                  # 2 pending, 1 never delivered
    assert rc.ping()                                                                         # the client holds a live pooled connection
    t0 = time.monotonic()
    docker_control("restart", timeout=170)
    restart_s = time.monotonic() - t0
    ready_s = _wait_ready()
    failures, first_ok = 0, None
    t1 = time.monotonic()
    while first_ok is None and time.monotonic() - t1 < 30:                                   # SAME client object as before the restart
        try:
            rc.ping()
            first_ok = time.monotonic() - t1
        except Exception as exc:
            failures += 1
            last = type(exc).__name__
            time.sleep(0.2)
    record("restart", docker_restart_s=round(restart_s, 2), ready_after_restart_s=round(ready_s, 2),
           failed_commands_on_stale_client=failures, first_ok_s=None if first_ok is None else round(first_ok, 4), last_error=locals().get("last"))
    assert first_ok is not None, "client did not reconnect"
    assert failures <= 1                                                                     # at most the stale pooled connection fails once
    assert rc.xlen(streams) == 3                                                             # AOF: stream entries survived
    assert [g["name"] for g in rc.xinfo_groups(streams)] == [group]                          # group survived
    assert rc.xpending(streams, group)["pending"] == 2                                       # pending entries survived
    handler = Recorder()
    c = consumer(Session, rc, streams, ns, handler)
    assert c.run_once() == {"processed": 3}                                                  # 2 reclaimed + 1 new: nothing lost
    assert sorted(handler.calls) == sorted(row_ids)
    assert rc.xpending(streams, group)["pending"] == 0


# ---- f. Redis down at startup / during operation: bounded failure, relay backs off, nothing lost -------------------------
def test_f_redis_down_bounded_failure_relay_backs_off_and_loses_nothing(env, rc, ns, streams, docker_control, monkeypatch):
    import redis
    client, ids, h, Session = env
    row_ids = [new_event(Session, ids["a"], i) for i in (1, 2)]
    docker_control("stop", timeout=170)
    # startup with Redis absent: construction is lazy, the first command fails within the configured timeouts
    monkeypatch.setenv("REDIS_URL", TEST_URL)
    fresh = redis_client()
    t0 = time.monotonic()
    with pytest.raises(redis.exceptions.RedisError) as info:
        fresh.ping()
    ping_s = time.monotonic() - t0
    fresh.close()
    t0 = time.monotonic()
    with pytest.raises(redis.exceptions.RedisError) as info_pooled:                          # the already-connected client too
        rc.ping()
    pooled_s = time.monotonic() - t0
    record("redis_stopped", fresh_client_ping_fail_s=round(ping_s, 3), pooled_client_ping_fail_s=round(pooled_s, 3),
           error=type(info.value).__name__)
    assert ping_s < 3 + 5 + 2 and pooled_s < 3 + 5 + 2           # connect_timeout 3 + socket_timeout 5 (+ slack): never a hang
    assert _is_transient_publish_error(info.value)

    delays, iteration_s = [], []
    n = {"i": 0}

    def should_stop():
        n["i"] += 1
        return n["i"] > 7

    def fake_sleep(seconds):
        delays.append(seconds)
        iteration_s.append(time.monotonic())

    t0 = time.monotonic()
    run_relay_loop(Session, rc, should_stop, idle_seconds=0.01, sleep=fake_sleep)            # must not raise or exit
    record("relay_loop_redis_down", iterations=len(delays), backoff_delays=delays, wall_s=round(time.monotonic() - t0, 2))
    assert delays[:3] == [1, 2, 4]                                                           # exponential backoff
    for r in row_ids:                                                                        # nothing lost, nothing dead-lettered
        assert outbox_state(Session, r) == {"published": False, "attempts": 0, "dead": False}

    docker_control("start", timeout=170)
    ready_s = _wait_ready()
    t0 = time.monotonic()
    n["i"] = 0
    run_relay_loop(Session, rc, should_stop, idle_seconds=0.01, sleep=lambda s: None)        # the SAME client object, after Redis returned
    record("relay_recovery", ready_after_start_s=round(ready_s, 2), published_within_s=round(time.monotonic() - t0, 3))
    assert rc.xlen(streams) == 2
    assert all(outbox_state(Session, r)["published"] for r in row_ids)


# ---- g. pause (network black hole) mid-loop: timeout behaviour and recovery ------------------------------------------------
def test_g_pause_times_out_then_recovers_after_unpause(env, rc, ns, streams, docker_control):
    import redis
    client, ids, h, Session = env
    row_id = new_event(Session, ids["a"], 1)
    assert rc.ping()                                                                         # live pooled connection
    docker_control("pause", timeout=170)
    t0 = time.monotonic()
    with pytest.raises(redis.exceptions.RedisError) as info:
        relay_once(Session, rc, streams)                                                     # XADD into a frozen server
    paused_s = time.monotonic() - t0
    record("redis_paused_xadd", seconds=round(paused_s, 3), error=type(info.value).__name__)
    assert paused_s < 5 * 3 + 5                                                              # socket_timeout 5 (x retries, if any) + slack
    assert _is_transient_publish_error(info.value)                                           # transient: never counts against the event
    assert outbox_state(Session, row_id) == {"published": False, "attempts": 0, "dead": False}

    docker_control("unpause", timeout=170)
    t0 = time.monotonic()
    rc.ping()                                                                                # same client object
    recovery_s = time.monotonic() - t0
    record("redis_unpaused_recovery", first_command_s=round(recovery_s, 3))
    time.sleep(0.5)
    # The XADD that timed out may or may not have been executed by the server once unpaused (the client cannot know): the relay
    # left the row unpublished, so the next pass publishes again. That is the documented at-least-once duplicate.
    assert relay_once(Session, rc, streams) == 1
    entries = rc.xrange(streams)
    record("paused_xadd_duplicates", stream_entries_for_one_event=len(entries))
    assert 1 <= len(entries) <= 4
    assert {f["event_id"] for _, f in entries} == {row_id}
    handler = Recorder()
    c = consumer(Session, rc, streams, ns, handler)
    c.run_once()
    assert handler.calls == [row_id]                                                         # the inbox absorbs every duplicate
    assert inbox_count(Session) == 1


# ---- h. heartbeat TTL ---------------------------------------------------------------------------------------------------------
class _KeyMap:
    """register_worker_heartbeat hard-codes the key `aurora:workers`; map it to this test's namespace, everything else is the real client."""

    def __init__(self, client, key):
        self._c, self._k = client, key

    def hset(self, key, *a, **kw):
        return self._c.hset(self._k if key == "aurora:workers" else key, *a, **kw)

    def expire(self, key, *a, **kw):
        return self._c.expire(self._k if key == "aurora:workers" else key, *a, **kw)


def test_h_heartbeat_ttl_is_per_hash_not_per_worker(rc, ns):
    key = f"{ns}:workers"
    hb = _KeyMap(rc, key)
    register_worker_heartbeat("worker-alive", client=hb, ttl_seconds=60)
    ttl = rc.ttl(key)
    record("heartbeat_ttl", ttl_seconds=ttl)
    assert 170 <= ttl <= 180                                                                 # ttl_seconds * 3 = 180 documented, on the WHOLE hash

    # a worker that died an hour ago leaves its field behind ...
    rc.hset(key, "worker-dead", json.dumps({"worker_id": "worker-dead", "last_seen": time.time() - 3600}))
    time.sleep(1.1)
    register_worker_heartbeat("worker-alive", client=hb, ttl_seconds=60)                     # ... and every beat of ANY worker renews the hash TTL
    assert rc.ttl(key) >= 178
    fields = rc.hgetall(key)
    assert set(fields) == {"worker-alive", "worker-dead"}                                    # CURRENT BEHAVIOUR (weakness): the stale entry lingers
    assert time.time() - json.loads(fields["worker-dead"])["last_seen"] > 3000               # consumers of the hash must filter on last_seen
    assert rc.httl(key, "worker-dead") == [-1]                                               # no per-field TTL is set

    # the whole hash does expire once NOBODY beats
    key2 = f"{ns}:workers2"
    register_worker_heartbeat("w", client=_KeyMap(rc, key2), ttl_seconds=1)                  # EXPIRE 3 s
    assert rc.exists(key2) == 1
    time.sleep(3.6)
    assert rc.exists(key2) == 0                                                              # the heartbeat set is disposable


# ---- i. connection exhaustion ------------------------------------------------------------------------------------------------
def test_i_connection_exhaustion_gives_clear_error_not_a_hang(rc, ns):
    import redis
    admin = redis.Redis.from_url(TEST_URL, decode_responses=True)
    original = int(admin.config_get("maxclients")["maxclients"])
    hogs = []
    try:
        connected = int(admin.info("clients")["connected_clients"])
        limit = connected + 3                                   # admin + rc + 1 spare; the hogs fill the rest
        admin.config_set("maxclients", limit)
        while True:
            c = redis.Redis.from_url(TEST_URL, socket_connect_timeout=2, socket_timeout=2)
            try:
                c.ping()
                hogs.append(c)
            except redis.exceptions.RedisError:
                c.close()
                break
            assert len(hogs) < 10, "maxclients did not take effect"
        t0 = time.monotonic()
        with pytest.raises(redis.exceptions.ConnectionError) as info:                       # the production client, server is full
            fresh = redis_client()
            fresh.ping()
        elapsed = time.monotonic() - t0
        record("maxclients_reached", seconds=round(elapsed, 3), error=type(info.value).__name__,
               message=str(info.value)[:120], maxclients=limit, hogs=len(hogs))
        assert elapsed < 10
        assert "max number of clients" in str(info.value).lower() or "connection" in str(info.value).lower()
        assert _is_transient_publish_error(info.value)          # the relay backs off instead of dead-lettering events
    finally:
        for c in hogs:
            c.close()
        admin.config_set("maxclients", original)
        assert int(admin.config_get("maxclients")["maxclients"]) == original
        admin.close()
    time.sleep(0.2)
    assert redis_client().ping() is True                         # recovered once connections are released


def test_i1_pool_limit_default_and_validation(monkeypatch):
    monkeypatch.setenv("REDIS_URL", TEST_URL)
    monkeypatch.delenv("REDIS_MAX_CONNECTIONS", raising=False)
    assert redis_client().connection_pool.max_connections == distributed_runtime.DEFAULT_REDIS_MAX_CONNECTIONS == 50
    monkeypatch.setenv("REDIS_MAX_CONNECTIONS", "7")
    assert redis_client().connection_pool.max_connections == 7
    for bad in ("0", "-3", "many"):
        monkeypatch.setenv("REDIS_MAX_CONNECTIONS", bad)
        with pytest.raises(ValueError, match="REDIS_MAX_CONNECTIONS"):
            redis_client()


def test_i2_client_side_pool_limit_is_a_clear_error(monkeypatch):
    import redis
    monkeypatch.setenv("REDIS_URL", TEST_URL)
    monkeypatch.setenv("REDIS_MAX_CONNECTIONS", "2")
    client = redis_client()
    pool = client.connection_pool
    held = [pool.get_connection(), pool.get_connection()]
    t0 = time.monotonic()
    try:
        with pytest.raises(redis.exceptions.ConnectionError, match="Too many connections"):
            client.ping()
    finally:
        for conn in held:
            pool.release(conn)
        client.close()
    elapsed = time.monotonic() - t0
    record("client_pool_exhausted", seconds=round(elapsed, 4), max_connections=2)
    assert elapsed < 1                                          # immediate and explicit, never a hang


# ---- j. memory pressure -------------------------------------------------------------------------------------------------------
def test_j_oom_on_xadd_is_a_relay_failure_not_silent_loss(env, rc, ns, streams):
    import redis
    client, ids, h, Session = env
    admin = redis.Redis.from_url(TEST_URL, decode_responses=True, socket_timeout=60)    # the filler is not the client under test
    cfg = admin.config_get("maxmemory")
    policy = admin.config_get("maxmemory-policy")["maxmemory-policy"]
    if int(cfg["maxmemory"]) == 0:
        pytest.skip("the test server has no maxmemory cap")
    filler, blob = f"{ns}:filler", "x" * 262_144
    row_id = new_event(Session, ids["a"], 1)
    # Redis does not count the AOF write buffer toward maxmemory, and that buffer is flushed every second, so with AOF on the refusal
    # boundary moves by tens of MB between two commands (measured). AOF is switched off on the TEST server for this test only, so the
    # boundary is deterministic; it is restored in `finally`.
    aof_before = admin.config_get("appendonly")["appendonly"]
    admin.config_set("appendonly", "no")
    try:
        # 1. Fill to the real 64 MB cap with big entries: the server refuses (OutOfMemoryError) once used_memory is over the cap.
        oom_after = None
        for _ in range(600):
            try:
                admin.xadd(filler, {"b": blob})
            except redis.exceptions.OutOfMemoryError:
                oom_after = admin.xlen(filler)
                break
        assert oom_after is not None, "server never hit maxmemory"
        # 2. Redis compares used_memory (which includes transient client buffers that shrink within a second) with the cap, so right at
        #    the cap an event-sized XADD can still squeeze in. Lower the cap on the TEST server to 2 MB below the current usage so the
        #    "server is over its limit" state is stable; it is restored in `finally`.
        used_at_cap = int(admin.info("memory")["used_memory"])
        admin.config_set("maxmemory", used_at_cap - 2 * 1024 * 1024)
        used = int(admin.info("memory")["used_memory"])
        record("oom", policy=policy, maxmemory=int(cfg["maxmemory"]), used_memory=used, filler_entries_at_first_oom=oom_after,
               filler_mb_at_first_oom=round(oom_after * 0.25, 1), used_memory_at_first_refusal=used_at_cap, cap_lowered_to=used_at_cap - 2 * 1024 * 1024)
        with Session() as db:
            with pytest.raises(redis.exceptions.OutOfMemoryError) as info:
                relay_outbox_events_once(db, rc, stream=streams)                             # the relay's real XADD is rejected
        assert _is_transient_publish_error(info.value)                                       # transient: back off, retry, never dead-letter
        assert outbox_state(Session, row_id) == {"published": False, "attempts": 0, "dead": False}   # no silent loss
        # what still works under noeviction + OOM: acknowledging (frees memory), reading, introspection
        assert rc.ping() is True
        assert rc.xlen(filler) >= oom_after
        admin.delete(filler)                                                                    # memory freed -> the relay publishes the SAME event
        assert relay_once(Session, rc, streams) == 1
        assert outbox_state(Session, row_id)["published"] is True
        assert rc.xlen(streams) == 1
    finally:
        admin.delete(filler)
        admin.config_set("maxmemory", cfg["maxmemory"])
        admin.config_set("appendonly", aof_before)
        admin.close()
