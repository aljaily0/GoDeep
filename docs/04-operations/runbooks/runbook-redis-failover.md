# Runbook: Redis failure / failover

Topology (HA compose `docker-compose.ha.yml:185-330`): `redis-primary`, `redis-replica1`, `redis-replica2`, `redis-sentinel1..3` (ports 26379-26381, master name `aurora-redis`). Applications use Sentinel when `REDIS_SENTINEL_NODES` is set (`backend/app/distributed_runtime.py:35-65`, `REDIS_SENTINEL_MASTER` default `aurora-redis`, passwords `REDIS_PASSWORD`/`REDIS_SENTINEL_PASSWORD`); otherwise `REDIS_URL` (single node, `docker-compose.yml` service `redis`). The persistence mode is AOF `everysec` (`docker-compose.ha.yml:191`), i.e. up to ~1 s of acknowledged writes can be lost on a crash; replication is asynchronous.
Status: not exercised live (Phase 11 validation report: Sentinel failover never run). Alert `AuroraRedisDown` exists only for the single-node stack (`redis_up`); the HA stack has no Redis exporter (see `required-instrumentation.md` D2).

## What Redis holds and what breaks
- Event stream `aurora:events` (outbox relay target) and job stream/consumer group (`distributed_runtime.py`): relay and workers fail while Redis is unavailable. **No data in PostgreSQL is lost**: `outbox_events` keeps unpublished rows; transient errors do not dead-letter events (`enterprise_core.py:410-416`). The relay backs off up to 30 s and drains when Redis returns.
- Worker heartbeat hash `aurora:workers` (liveness only). Loss means metrics blink to "no data".
- API request handling does not depend on Redis for `/api/v1` (verify for your build: `auth_rate_limit.py` and other modules may; check `grep -n redis backend/app/*.py` before relying on this).

## Triage
1. Single node: `docker compose ps redis`, `docker compose logs --tail 100 redis`, `docker compose exec redis redis-cli ping`.
2. HA: ask each Sentinel who is master and what it thinks:
   HA Redis/Sentinel are TLS only: every `redis-cli` below needs `--tls --cacert /etc/aurora-tls/ca.crt` (see `HA_TLS.md`).
   `redis-cli -h redis-sentinel1 -p 26379 -a "$REDIS_SENTINEL_PASSWORD" sentinel get-master-addr-by-name aurora-redis`
   `redis-cli -h redis-sentinel1 -p 26379 sentinel master aurora-redis` (flags, `num-slaves`, `num-other-sentinels`, `quorum`), `sentinel replicas aurora-redis`, `sentinel ckquorum aurora-redis`.
   On the master: `redis-cli -a "$REDIS_PASSWORD" info replication` (`role:master`, `connected_slaves:2`).
3. Application symptoms: `Outbox relay failed` / `Distributed worker iteration failed` log lines; `aurora_worker_up` dropping; outbox backlog growing (SQL in `runbook-outbox-relay-stuck.md`).

## Cases
- **Master down, Sentinels healthy**: Sentinel promotes a replica (after `down-after-milliseconds` + election; see `ha/redis/sentinel.conf`, which was **missing from `ha/` at inspection time** although the compose file mounts it). Do nothing but watch; clients rediscover the master (client timeouts 3 s connect/5 s socket, `distributed_runtime.py:41-46`). Confirm with `get-master-addr-by-name` and that workers recover.
- **No quorum (2 of 3 Sentinels down)**: no automatic failover. Restore a Sentinel first; as a last resort and with a second person, promote manually: `redis-cli -h <replica> -a "$REDIS_PASSWORD" replicaof no one`, then point the remaining replicas at it and reset Sentinel monitoring. Document it; risk of split-brain if the old master returns: it must be demoted/fenced (restarted as a replica of the new master) before it accepts writes.
- **Manual planned failover**: `redis-cli -p 26379 sentinel failover aurora-redis`.
- **Memory full / evictions**: `AuroraRedisMemoryHigh`; inspect `redis-cli info memory`, big keys in streams (`XLEN aurora:events`); trimming a stream that has unconsumed entries loses events for consumers: the source of truth is `outbox_events`, so events can be re-published by clearing `published_at` for the range (coordinate with consumers; duplicates are expected, dedupe is on `event_id`: consumers built on `backend/app/event_consumer.py` do this through the `processed_events` inbox). Dead-lettered events are requeued only through the audited platform endpoint (`runbook-outbox-relay-stuck.md`), never with manual SQL.
- **Data loss after failover**: acknowledged-but-unreplicated writes (up to ~1 s of XADDs/heartbeats) are gone. For events: rows were already marked `published_at` only after `XADD` succeeded, so a lost XADD that was acked may never reach consumers. Reconcile by comparing recent `outbox_events` (published) with the stream contents and re-publishing the missing ones by clearing `published_at` (consumers dedupe on `event_id`).

## Verify
`sentinel master aurora-redis` shows one master with 2 replicas and 2 other sentinels; workers `aurora_worker_up=1`; outbox backlog falling; `redis_up == 1` (single node).

## After the incident
Add Sentinel/Redis exporters to the HA stack (D2), alert on `sentinel` master changes, and rehearse the failover (kill the master container in a staging stack and time the recovery) because no such measurement exists.
