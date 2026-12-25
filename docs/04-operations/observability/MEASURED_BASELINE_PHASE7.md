# Measured baseline (Phase 7, single-node compose run)

Every number below was measured on the Phase 7 development run of `docker-compose.yml` (project `aurora-p7`). The
setup was one host with Docker Desktop at 4 GB RAM and 4 CPUs, and other work was often running on the same host at
the same time. The samples are small: one tenant, tens to hundreds of events. These numbers are **a baseline for
proposing targets, not production guarantees**, and no SLA is derived from them. Re-measure on the target
infrastructure before agreeing any SLO.

## 1. Measurements

| SLI | How measured | Result |
|---|---|---|
| API latency `POST /api/v1/organizations/{id}/approvals` | 30 sequential requests, client side (includes the outbox write, audit append and idempotency record in one transaction) | p50 296 ms, p95 411 ms, max 910 ms |
| API latency `GET /api/v1/organizations/{id}/approvals` | 30 sequential requests, client side | p50 45 ms, p95 125 ms, max 130 ms |
| Login (`POST /api/auth/login`, password hash) | 1 request | 1.6 s |
| Outbox write to stream publish (relay) | DB timestamps `published_at - created_at`, 30 events | p50 0.70 s, p95 1.32 s |
| Event end-to-end: write to consumer commit (notification created) | `processed_events.processed_at - outbox_events.created_at`, 30 events | p50 1.08 s, p95 1.65 s, max 1.82 s |
| Event end-to-end, single event on an idle stack | first approval of the run | 0.97 s (notification after 1.02 s) |
| Consumer processing time per message | `aurora_event_consumer_processing_seconds` | 0.54 s for the first message; the 200-event backlog drained at about 0.25 s per event |
| Consumer crash recovery (SIGKILL mid-batch, 200 events) | 13 committed before the kill; restart to ready 6.6 s; pending re-claim after the min-idle window | backlog fully drained 55 s after restart; 7 redeliveries; 0 duplicates; 0 lost; 0 poison |
| Graceful stop (`docker stop -t 30`) | per service | event-consumer 4.1 s, worker 3.6 s, distributed-worker 7.8 s, backend 4.5 s, worker-metrics-exporter 2.3 s (was 30 s plus SIGKILL before the fix); all exit 0 |
| Redis restart (single node, AOF) | WP2 real-Redis tests | 9 to 18 s unavailable; no data loss |
| Redis down: first client error | WP2 | 0.34 to 2.05 s; reconnect backoff 1/2/4/8/16/30 s |
| Alert delivery: API stopped to alert in Alertmanager | `AuroraApiTargetDown` (`for: 2m`) | firing at 2 min, present in Alertmanager (receiver `null`, see gaps) |
| Full stack down/up without volumes | 231 notifications, events and outbox rows, Redis stream | all identical after restart; nothing reprocessed |

## 2. Proposed targets derived from the measurements (to be agreed; not SLAs)

| SLI | Proposed objective | Headroom vs measured p95 |
|---|---|---|
| v1_enterprise latency | 95% < 0.5 s (unchanged in `slo-definitions.md`) | the measured p95 of 0.41 s for the POST leaves little margin on this host. Keep the threshold, and re-measure on production hardware before paging on it |
| Event end-to-end (write to consumer commit) | 99% < 10 s while the consumer is healthy | p95 1.65 s |
| Consumer recovery after a crash | backlog drained within 5 min | 55 s measured |
| Stalled-consumer detection | existing `AuroraEventConsumerStalled` (300 s, `for: 5m`) | detection about 10 min, which is acceptable for a ticket-level alert |

## 3. Gaps found while measuring

- **Alert routing:** Alertmanager has only a `null` receiver, so firing alerts reach nobody. Choosing a real
  receiver (mail, chat or pager) is an owner decision.
- **Log panels:** the `aurora-agent-kernel` and `aurora-outbox-relay` dashboards contain Loki log queries, but Loki
  is not part of the single-node run, so those panels show errors.
- **Zero-error ratios:** 5xx ratio panels and `aurora:http_error_ratio:*` show *no data* (not 0) while a group has
  no 5xx at all. Alerts are unaffected, because no data means not firing.
- **Counters reset:** counters restart with the process (Docker restart, redeploy). Use `rate()` and `increase()`
  windows, never raw values.
- **Not executed:** traces (OpenTelemetry SDK not installed; adding it is a new dependency that needs approval;
  `traceparent` and the correlation id are propagated and logged today), HA latency, multi-tenant load, and
  long-window (30-day) SLO evaluation.

## 4. Defects found and fixed during the measurements

1. The API crashed at import against a migrated database (`DuplicateTimeseries` for
   `aurora_outbox_dead_lettered_events`). Test: `backend/tests/test_metrics_registry.py`.
2. `worker`, `distributed-worker` and `worker-metrics-exporter` inherited the image's API health check and were
   always unhealthy. They now have real checks in both compose files.
3. `worker-metrics-exporter` ignored SIGTERM as PID 1. Test: `backend/tests/test_worker_metrics_exporter_shutdown.py`.
4. `AuroraAllApiInstancesDown` could never fire (`count()` over an empty vector). Test:
   `observability/prometheus/tests/aurora-platform-alerts-tests.yml`, which was verified to fail against the old rule.
5. The event consumer exported `aurora_rls_check_ok` at its default 0, so `AuroraRlsCheckNotOk` fired falsely. The
   consumer now runs the startup RLS check and exits 6 in strict environments when RLS is not enforced.
6. Grafana contacted grafana.com (update checks and usage reporting). This is disabled in both compose files.
