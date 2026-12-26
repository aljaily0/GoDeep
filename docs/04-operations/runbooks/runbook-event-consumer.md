# Runbook: event consumer (stalled, poison, gap, replay)

The consumer is the `event-consumer` compose service (`python -m app.event_consumer_worker`, `backend/app/event_consumer_worker.py`). It reads `aurora:events` through the Redis consumer group `aurora-consumers` as consumer name `inapp-notifications` and runs the handlers of `backend/app/event_handlers.py` (today: `aurora.approval.requested.v1` -> in-app notification for the organization's active owners/admins). Guarantees and design: `docs/01-architecture/platform-architecture/EVENTING.md`.

Alerts: `AuroraEventConsumerStalled`, `AuroraEventConsumerPoisonGrowing`, `AuroraEventConsumerPendingTooOld` (`observability/prometheus/rules/aurora-domain-alerts.yml`, group `aurora_domain_event_consumer`). Scrape job `aurora-event-consumer` (port 9202). Health: `/health` (liveness) and `/health/ready` (database, Redis, group, loop) on port 9203, container-internal.

Exit codes: 2 bad configuration, 3 Redis unreachable at startup, 4 database unreachable at startup, 5 shutdown drain timed out, 6 Row-Level Security not enforced for the database role (strict environments refuse to start, as the API does; see `runbook-rls-role-misconfiguration.md`). The container restarts (`unless-stopped`); a repeating exit 3/4 is a dependency outage, not a consumer bug.

## 1. Quick triage
```sh
docker compose ps event-consumer                      # health: healthy / unhealthy / restarting
docker compose logs --tail 200 event-consumer         # JSON logs: event_id, correlation_id, aggregate_type, aggregate_id
docker compose exec event-consumer python -c "import urllib.request,sys; print(urllib.request.urlopen('http://127.0.0.1:9203/health/ready').read())"
docker compose exec redis redis-cli -a "$REDIS_PASSWORD" XINFO GROUPS aurora:events        # pending, lag, last-delivered-id
docker compose exec redis redis-cli -a "$REDIS_PASSWORD" XPENDING aurora:events aurora-consumers - + 10
docker compose exec redis redis-cli -a "$REDIS_PASSWORD" XLEN aurora:events:poison
```
`/health/ready` answers 503 with the failing check name (`database`, `redis`, `group`, `loop`); error text is never returned (see the logs).

## 2. Stalled (`AuroraEventConsumerStalled`)
- Container absent / restarting: read the exit code (section above) and the last log lines. Exit 3/4: fix Redis (`runbook-redis-failover.md`) or the database; the consumer resumes by itself.
- Running but `loop` check failing: the loop is raising each iteration (`event consumer loop failed; backing off` with a traceback). Typical causes: Redis `NOGROUP` after the stream was deleted (the loop recreates the group), database role without access (check `rls_role_problems`), a Redis failover in progress.
- Running and healthy but nothing consumed while `outbox_events` has unpublished rows: the problem is upstream, see `runbook-outbox-relay-stuck.md`.
- Recovery is automatic after a kill or restart: entries pending for longer than `AURORA_EVENT_CONSUMER_CLAIM_MIN_IDLE_MS` (default 60000) are re-claimed by this or another consumer id; the inbox makes the re-run a no-op for events that had already committed.

## 3. Poison (`AuroraEventConsumerPoisonGrowing`)
Poison records are metadata only (`reason`, `consumer`, `source_id`, `event_id`, `event_type`, `organization_id`) in `aurora:events:poison`:
```sh
docker compose exec redis redis-cli -a "$REDIS_PASSWORD" XRANGE aurora:events:poison - + COUNT 20
```
By `reason`:
- `max_deliveries_exceeded`: the handler failed `AURORA_EVENT_CONSUMER_MAX_DELIVERIES` times (logs: `event handler failed (<ExceptionType>)` with the same event_id). Fix the cause (data, schema, dependency), then replay (section 5).
- `sequence_gap`: see section 4.
- `origin_not_found`, `organization_unknown`, `schema_*` / contract reasons: the envelope is malformed or forged, or its outbox row was pruned. Do NOT replay forged events; investigate the producer of `source_id`.

## 4. Gap (`result="gap"`, then `sequence_gap`)
An event of an aggregate arrived whose previous version this consumer never processed (stream trimmed, consumer started midway, an earlier event dead-lettered at the outbox). It is left pending (so `AuroraEventConsumerPendingTooOld` may fire) and goes to poison after the maximum number of deliveries. Check the outbox first: `SELECT ... FROM outbox_events WHERE dead_lettered_at IS NOT NULL` and requeue the earlier event (`EVENTING.md` section 4); the held later events then arrive in order and the gap resolves itself. If the earlier versions are intentionally gone, seed `consumer_aggregate_cursors` for that aggregate deliberately (owner decision, audited), then replay.

## 5. Replay
Never delete inbox rows to force a re-run. Replay is publishing the event again from its source of truth:
1. Dead-lettered at the outbox: requeue through `POST /api/v1/platform/outbox/dead-letters/{event_id}/requeue` (Platform Operator).
2. Consumer-side poison whose cause is fixed: the event is already in `outbox_events` (published). A platform operator re-queues it as a NEW delivery by re-adding the stream entry (`XADD aurora:events * <fields of the original entry>`); the inbox and the version cursor decide: an event that never committed is processed, one that committed is acknowledged as a duplicate. The poison record is evidence; it is not removed.
3. After a consumer-name change or a fresh group, the group starts at `0` and the cursors reject versions that are not `last_seq + 1`; seed cursors first.

## 6. Pending too old (`AuroraEventConsumerPendingTooOld`)
`XPENDING` shows the oldest entry, its consumer and delivery count. A high count with `result="failed"` is a failing handler (section 3 follows after the maximum deliveries); a `gap` is section 4; a dead consumer id is re-claimed automatically once idle for `CLAIM_MIN_IDLE_MS`, so an old entry on a healthy consumer means the claim is not running: check the loop (section 2).

## 7. Verify
Alert cleared, `/health/ready` is 200, `aurora_event_consumer_lag_messages` and `aurora_event_consumer_pending_messages` fall to 0, `aurora_event_consumer_results_total{result="processed"}` increases, and the poison length stops growing.

## 8. Limits of this runbook
Not rehearsed against a live Redis (the real-Redis integration is a separate work package). Replay step 2 is a manual operator procedure; no replay tool exists yet. The unit/PG tests use an in-memory stream.
