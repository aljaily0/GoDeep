# Runbook: outbox relay stuck / poison event

Alerts that exist: `AuroraWorkerRoleDown`, `AuroraDistributedWorkerAbsent` (indirect: the relay runs as a thread in the `distributed-worker`, `backend/distributed_worker.py:24-28,42`).
Alerts that do NOT exist yet (no metric): backlog, oldest unpublished age, dead letters (`required-instrumentation.md` O1-O6). Until then detection is by these SQL queries and log lines.

## 1. How the relay works (what to expect)
- `relay_outbox_events_once` (`backend/app/enterprise_core.py:436-503`) takes a cluster-wide PostgreSQL advisory lock (`RELAY_LOCK_KEY = 0x41555231`, `:406`), reads up to 100 unpublished, not-dead-lettered rows ordered by `seq`, `XADD`s each to the Redis stream `aurora:events` (`EVENT_STREAM`), then sets `published_at`. Delivery is at-least-once; consumers dedupe on `event_id`.
- Transient errors (connection/timeout/read-only/busy-loading) never count against an event: the loop backs off 1s, 2s, 4s ... up to 30s (`outbox_relay.py:37-41`) and logs `Outbox relay failed (attempt N)`.
- A non-transient publish error increments `attempts` and stores `last_error` (exception class name); at `RELAY_MAX_ATTEMPTS = 5` the row gets `dead_lettered_at` and the relay skips it (`:409-433`), logging `outbox event <id> dead-lettered after N failed publishes`. Dead letters are kept for operators; **nothing reprocesses them automatically**.

## 2. Diagnose (run as the owner or a monitoring role; the application role is subject to RLS and sees nothing without `app.org_id`)
```sql
-- backlog and lag
SELECT count(*) AS unpublished,
       coalesce(extract(epoch FROM now() - min(created_at)), 0) AS oldest_age_seconds
FROM outbox_events WHERE published_at IS NULL AND dead_lettered_at IS NULL;
-- dead letters and why
SELECT id, organization_id, event_type, attempts, last_error, created_at, dead_lettered_at
FROM outbox_events WHERE dead_lettered_at IS NOT NULL ORDER BY dead_lettered_at DESC LIMIT 50;
-- is some relay holding the lock right now?
SELECT l.pid, a.state, a.query_start, a.application_name
FROM pg_locks l JOIN pg_stat_activity a USING (pid)
WHERE l.locktype = 'advisory' AND l.objid = (x'41555231'::int);
```
Also: `docker compose logs --tail 200 distributed-worker`, Redis health (`docker compose exec redis redis-cli ping`), and Grafana `AURORA / Outbox relay`.

## 3. Cases
- **No distributed-worker running / heartbeat stale**: restart it (`docker compose up -d distributed-worker`); check why it died (OOM, DB/Redis connectivity).
- **Worker alive, backlog growing, no "Outbox relay failed" logs, lock not held**: the relay thread may have died (the worker's main loop keeps heart-beating and `redis`/`DB` errors inside the thread are caught, but an unexpected exception kills it silently). Restart the worker. Record this: it is exactly the gap O5 in `required-instrumentation.md` closes.
- **Backlog growing, "Outbox relay failed" with Redis errors**: this is a Redis outage; see `runbook-redis-failover.md`. After Redis returns the backlog drains in batches of 100 with no manual action; ordering is preserved per `seq`.
- **Lock held by an old PID / dead connection**: a relay that lost its lock connection stops by design. A long-lived idle-in-transaction session holding the advisory lock blocks all relays: identify the PID above and `SELECT pg_terminate_backend(<pid>)` only after confirming it is a relay session (`application_name`/query text).
- **Dead-lettered (poison) event**: do not delete rows. Read `last_error` (exception class only, by design) and reproduce with the event payload in a non-production environment. After fixing the cause (e.g. oversized/invalid field for the stream), requeue through the AUDITED endpoint, never with manual SQL (Phase 6; `docs/01-architecture/platform-architecture/EVENTING.md`): `GET /api/v1/platform/outbox/dead-letters` (metadata only, cursor paged) then `POST /api/v1/platform/outbox/dead-letters/{event_id}/requeue` with `{"reason": "..."}` (>= 10 chars) and an `Idempotency-Key` header, as a Platform Operator (`AURORA_PLATFORM_OPERATOR_USER_IDS`). Every attempt is recorded in the append-only `outbox_requeue_events`.
  While an event is dead-lettered, LATER events of the same aggregate are HELD (not skipped; gauge `aurora_outbox_held_events`, `aurora_outbox_dead_lettered_events`). The requeue releases them and they are published in order, so per-aggregate order is preserved.

## 4. Verify
Backlog query returns 0 (or falling), `oldest_age_seconds` small, no new relay error logs for 15 minutes, a test consumer sees events on `aurora:events`.

## 5. Limits of this runbook
Not exercised against a live broker failure. The audited dead-letter requeue endpoint is covered by automated tests only, not rehearsed against a live broker failure.
