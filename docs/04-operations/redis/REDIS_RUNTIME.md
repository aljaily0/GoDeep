# Redis runtime: uses, failure behaviour and validation (Phase 7, WP2)

Scope: the single-node Redis of `docker-compose.yml` (service `redis`, `redis:7.4-alpine`, AOF `everysec`, `requirepass`).
Evidence: `backend/tests/test_redis_real.py` and `backend/tests/test_outbox_relay_redis.py`, run against a REAL Redis server through the
production client construction (`distributed_runtime.redis_client()`). A fake/in-memory Redis is not accepted as evidence for anything in this
document. Numbers below were measured on a Windows 10 / Docker Desktop host with 4 GB RAM; they are bounds to reason with, not SLAs.

## 1. Principle: PostgreSQL is the source of truth, Redis is transport

Nothing in Redis is the only copy of a business fact. Every Redis structure is either a delivery channel for rows that still exist in
PostgreSQL (outbox / jobs) or an ephemeral observation (heartbeats). There is no Redis cache, rate limiter or session store, and locks
are PostgreSQL advisory locks, so a total Redis loss cannot lose or corrupt committed state; it can only delay delivery.

## 2. Every use of Redis

| Use | Key / namespace | Writer / reader | Disposable? | Survives restart? | PostgreSQL source of truth | Behaviour when Redis is down | Staleness acceptable | TTL / bound |
|---|---|---|---|---|---|---|---|---|
| Domain event stream | `aurora:events` (`EVENT_STREAM`) | relay `XADD` (`enterprise_core.relay_outbox_events_once`, loop in `outbox_relay.py`) / consumers `XREADGROUP` | Yes: re-publishable from the outbox | Yes (AOF everysec; consumer group and pending list survive, measured) | `outbox_events` (`published_at IS NULL` = not yet delivered); consumer inbox `processed_events`, cursors `consumer_aggregate_cursors` | Relay fails with a transient error, backs off 1,2,4,8,16,30,30 s, rows stay unpublished (attempts not incremented, nothing dead-lettered); published after Redis returns | Yes (at-least-once, consumers dedupe on `event_id`) | `MAXLEN ~ settings.outbox_stream_maxlen` (default 1,000,000, approximate trim) |
| Consumer group state | group `aurora-consumers` (`event_consumer.DEFAULT_GROUP`) | `XGROUP CREATE` (BUSYGROUP tolerated), `XACK`, `XAUTOCLAIM`, `XPENDING` | Rebuildable only as "from 0" (replays, deduped by the inbox) | Yes (AOF) | `processed_events` inbox + cursors decide what is really done | Consumer loop backs off `5 x idle_seconds`; nothing is acked, so nothing is lost | Yes | none |
| Poison stream | `aurora:events:poison` | consumer `XADD` (metadata only) | Operational record, not business data | Yes (AOF) | The rejected event still exists in `outbox_events` | Poison write fails -> message not acked, stays pending, retried | Yes | `MAXLEN ~ 10,000` (`poison_maxlen`) |
| Job stream | `aurora:jobs` (`JOB_STREAM`), group `aurora-workers` | `publish_outbox_once` `XADD`, `distributed_worker.py` `XREADGROUP` | Yes | Yes (AOF) | `distributed_jobs` + `distributed_outbox` | Outbox rows stay unpublished; jobs stay `pending` | Yes (lease + attempts in PostgreSQL absorb duplicates) | **None: no MAXLEN on `aurora:jobs`** (gap, see section 7) |
| Worker heartbeat | hash `aurora:workers` | `register_worker_heartbeat` `HSET`+`EXPIRE`; `worker_metrics_exporter.py` `HGETALL` | Yes, purely observational | No need (workers re-beat within seconds) | none (not business data) | Heartbeat call raises; metrics show no workers | Yes | `EXPIRE 180 s` (3 x `ttl_seconds=60`) on the WHOLE hash, see section 5.h |
| Legacy `publish_event` | `EVENT_STREAM` | no callers | n/a | n/a | n/a | n/a | n/a | none |

Namespaces: stream, group and job names come from `EVENT_STREAM` / `JOB_STREAM` / `JOB_CONSUMER_GROUP` / `DB 0`. They are read at import time
(`distributed_runtime.py`), so a change needs a process restart. Tests use a unique `aurtest:<uuid>` namespace per test and patch the constants.

## 3. Client construction (`redis_client()`)

URL mode (`REDIS_URL`) or Sentinel (`REDIS_SENTINEL_NODES`); optional TLS (`REDIS_TLS*`). Common settings: `decode_responses=True`,
`socket_connect_timeout=3`, `socket_timeout=5`, `health_check_interval=30`, and (new in this work package) `max_connections`
(`REDIS_MAX_CONNECTIONS`, default 50, invalid value -> `ValueError`, Sentinel/TLS behaviour unchanged).

Deliberately NOT added: automatic command retries. The measurements (section 5.e/f/g) show the app recovers without them: redis-py detects a
dead pooled connection when it is checked out, the relay/consumer loops already back off and re-try, and a client-side retry of `XADD`
after a timeout would only create more duplicates (section 5.g). Revisit only with evidence of a failure that the loops do not absorb.

## 4. Test server and how to run

Isolated container `aurora-test-redis` (image `redis:7.4-alpine`), `127.0.0.1:56379`, `--appendonly yes --appendfsync everysec`,
`--requirepass <random>`, `--maxmemory 64mb --maxmemory-policy noeviction`. Difference from `docker-compose.yml`: production sets NO
`maxmemory` (so no OOM refusal, but the container can be killed by the host OOM killer) and no eviction policy; the test server adds the
cap only to make memory pressure testable. The persistence flags are identical.

The tests need `TEST_REDIS_URL` (and `TEST_REDIS_CONTAINER=aurora-test-redis` for stop/pause/restart). They skip cleanly without them and never
touch any other container. The evidence engine inherits the environment, so a wrapper that exports the variables runs them as an engine unit
(the PostgreSQL runner pattern): `redis_runner.sh python scripts/testing/aurora_tests.py run --only backend-sqlite:backend/tests/test_redis_real.py`.
Caveat: `TEST_REDIS_URL` is not part of the engine's environment fingerprint, so a run without Redis (all skipped) and one with Redis record
the same evidence key; check the `counts.skipped` field of the run record (it must be 0).

## 5. Measured failure behaviour (real Redis)

| # | Scenario | Result |
|---|---|---|
| a | Authentication | Wrong or missing password -> `AuthenticationError` in <0.1 s on the first command; the error text does not echo the password; the relay classifies it as transient (no event is dead-lettered by a credential rotation). Right password works. |
| b | Relay -> real consumer | `run_relay_loop` XADDs 3 events, `EventConsumer` reads them with `XREADGROUP`, handler runs once each, inbox rows committed, `XPENDING`=0 only after commit. A failing handler leaves the message pending and the inbox empty. |
| c | `XAUTOCLAIM` | A message read by a "crashed" consumer and never acked is not stolen before `claim_min_idle_ms`; after the idle time a second consumer id reclaims and processes it (0.03-0.44 s), delivery count becomes 2, pending 0. |
| d | BUSYGROUP | The real server answers `BUSYGROUP`; `EventConsumer.ensure_group` and `ensure_consumer_group` swallow only that, repeated calls never reset the group or its pending list. |
| e | `docker restart` | Restart 9-18 s (docker). Stream (3 entries), group and 2 pending entries all survived (AOF); the SAME client object needed 0 failed commands to reconnect (dead pooled connection detected at checkout); a new consumer then processed the 2 reclaimed + 1 new message, nothing lost. |
| f | Redis stopped | `redis_client()` is lazy; first command fails with `ConnectionError` in 0.3-2.0 s (bound asserted: <10 s = connect 3 s + socket 5 s + slack). Relay loop did not raise: 7 iterations, back-off 1, 2, 4, 8, 16, 30, 30 s; outbox rows stayed `published=False, attempts=0, dead_lettered=NULL`. After `docker start` the same client published both events within 0.03-0.1 s. |
| g | `docker pause` (black hole) | XADD fails with `TimeoutError` after 5.0 s (= `socket_timeout`); transient, row stays unpublished. After `unpause` the first command succeeds in 0.02-0.05 s. The timed-out XADD WAS executed by the server once unpaused and the relay published again, so one event produced 2 stream entries; the consumer processed it once (inbox dedupe). This is the documented at-least-once duplicate. |
| h | Heartbeat TTL | `EXPIRE` is 180 s on the whole hash `aurora:workers`. Every beat of any worker renews it, so the field of a worker that died an hour ago stays in the hash (no per-field TTL, `HTTL` = -1) as long as one worker beats. The hash vanishes only when nobody beats (verified with `ttl_seconds=1`: gone after 3 s). Current behaviour is asserted by the test; readers must filter on `last_seen`. Possible fix (not applied, semantic change): per-worker keys `aurora:workers:<id>` with their own `EXPIRE`, or `HEXPIRE` (Redis >= 7.4). |
| i | Connection exhaustion | With `maxclients` lowered to 4 on the test server and filled, a new app client gets `ConnectionError: max number of clients reached` in <0.2 s (no hang; transient for the relay). Server setting restored. The client-side cap `REDIS_MAX_CONNECTIONS` turns a leak into an immediate `ConnectionError: Too many connections` (0 s) before the server limit hurts other services. |
| j | Memory pressure | With `maxmemory 64mb` + `noeviction`, XADD of 256 KB entries is refused (`OutOfMemoryError`) after 199 entries (49.8 MB of payload; the rest is overhead/buffers). The relay's XADD then raises `OutOfMemoryError`, classified transient: the outbox row stays unpublished, attempts 0, not dead-lettered, and the SAME event is published after memory is freed. Reads, `PING` and `XLEN` keep working. Caveats measured: Redis does not count the AOF write buffer toward the cap and compares usage that includes transient client buffers, so right at the cap small commands can still squeeze in; the test lowers the cap by 2 MB (test server only) for a stable state. The test also switches AOF off for its duration and restores it. |

## 6. Operational decisions

- Eviction: keep `noeviction` (or no `maxmemory`). Any `allkeys-*` policy would silently evict stream data; it is forbidden for this deployment.
- Production sets no `maxmemory`. Recommended (compose change proposed in the WP2 report, not made here): `--maxmemory <70% of the container limit> --maxmemory-policy noeviction`, so a runaway stream becomes a loud, transient relay failure (alert on the relay loop-failure counter and the outbox backlog) instead of a container kill.
- HA: Sentinel exists in `docker-compose.ha.yml` (primary + replicas + 3 sentinels, TLS tested earlier). It is NOT validated in this phase: the 4 GB host RAM cannot run it next to the rest of the stack, and the owner approved the single-node scope. Single node consequences: a Redis outage stops delivery (not business writes); recovery needs no data repair because PostgreSQL still holds every undelivered row.
- Durability window: AOF `everysec` can lose up to ~1 s of acknowledged writes on a hard crash (not tested: `docker restart` is a graceful stop). Loss is harmless for the event stream because the relay marks `published_at` only after XADD succeeded and a lost entry is only lost if the row was already marked; a Redis loss after marking is the one case that needs the outbox replay procedure (`runbook-event-consumer.md`).

## 7. Remaining gaps

1. `aurora:jobs` has no `MAXLEN` (unbounded growth under a stuck consumer); proposed in the WP2 report (forbidden/unowned file).
2. Heartbeat stale-field behaviour (5.h) is documented, not fixed.
3. Sentinel failover and replica promotion are not validated; TLS against a real server was validated in an earlier phase only.
4. A hard kill (`docker kill`) AOF loss window and a very large AOF load (`BusyLoadingError`) were not exercised.
5. `distributed_worker.py` / `worker_metrics_exporter.py` were not run against the real server in this work package (only the shared client and stream helpers were).
