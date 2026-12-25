# SLO definitions and alert catalogue

All targets are **proposals** to be agreed with the organization. No production traffic data exists; a measured single-node development baseline (Phase 7) and the targets proposed from it are in `MEASURED_BASELINE_PHASE7.md`. Rule files: `observability/prometheus/rules/`. Validation commands and results are in the observability agent report; unit test: `observability/prometheus/tests/slo-burn-tests.yml`.

## 1. API SLOs (implementable today from `ai_business_os_http_*`)

Route groups are regexes over the route template label (`observability/prometheus/rules/aurora-slo-recording.yml`):

| `route_group` | `route` regex | Latency threshold (95% faster than) |
|---|---|---|
| `v1_enterprise` | `/api/v1/organizations/[^/]+/(approvals\|audit-events).*` | 0.5 s |
| `v1_tasks` | `/api/v1/organizations/[^/]+/tasks.*` | 0.5 s |
| `v1_agent_executions` | `/api/v1/organizations/[^/]+/agent-executions.*` | 5 s (the POST runs the agent inline) |
| `legacy_api` | `/api/(companies\|auth\|me\|setup).*` | 1 s |

- Availability SLI: 1 - (responses with status 5xx / all responses) per group; SLO 99.5% over 30 days. Client errors (4xx incl. 401/403/409/422/428) are not failures. **Limitation:** agent executions that fail inside the kernel return HTTP 201, so they do not count (see `required-instrumentation.md` K1).
- Latency SLI: share of requests slower than the group threshold, from the default histogram buckets (le 0.5, 1.0, 5.0); SLO 95% faster, 30 days.
- Multi-window burn-rate alerts (SRE workbook): availability 14.4x over 1h and 5m, 6x over 6h and 30m (page); 3x over 1d and 2h, 1x over 3d and 6h (ticket). Latency: 6x over 6h and 30m, 1x over 3d and 6h. Alerts require >0.01 req/s on the long window to avoid noise on idle groups.
- The `/health*` and `/metrics` routes are excluded from the groups; unmatched routes (`route="unmatched"`) are excluded.

## 2. Platform alerts (`aurora-platform-alerts.yml`)

| Alert | Signal | Severity |
|---|---|---|
| `AuroraApiTargetDown`, `AuroraAllApiInstancesDown` | `up{job="ai-business-os-api"}` | critical |
| `AuroraScrapeTargetDown` | `up` of any other job | warning |
| `AuroraDatabaseReadinessFailing` | `/health/ready` 503 count (DB `SELECT 1` failing) | critical |
| `AuroraReadinessProbeSilent` | nobody probes `/health/ready` for 15 min (the alert above would be blind) | warning |
| `AuroraWorkerRoleDown`, `AuroraDistributedWorkerAbsent` | `aurora_worker_up` (relay liveness, indirect) | critical |
| `AuroraRedisDown`, `AuroraRedisMemoryHigh`, `AuroraRedisRejectingConnections` | `redis_*` (single-node stack only) | critical / warning |

## 3. Requested SLOs with NO metric today (not alerted, not faked)

| Area | Intended SLO (proposal) | Blocked by |
|---|---|---|
| Outbox relay lag | 99% of events published within 60 s; 0 dead-lettered events unacknowledged > 1 h | O1-O6 |
| Dead / poison events | any dead letter is a ticket, growth is a page | O3 |
| Agent refusals / failures by reason | refusal ratio < 20% over 15 min (tunable); failure ratio < 5% | K1, K2 |
| Audit-chain verification | 0 invalid verifications; every organization verified at least every 2 h | A1-A3 |
| Kill-switch activations | any activation notifies the incident channel | K3-K6 (no activation path exists beyond SQL/library) |
| RLS startup/runtime check | 0 failures | R1-R4 (today only visible as `up == 0`) |
| PostgreSQL health | replication lag, connections, leader changes | D1 (no exporter) |
| Backup freshness | newest verified backup younger than 2 x interval | D4 |

## 4. Required wiring (compose owner)
- Mount `./observability/prometheus/rules` at `/etc/prometheus/rules:ro` in the `prometheus` services of `docker-compose.yml` and `docker-compose.app-ha.yml` (the config files already reference `/etc/prometheus/rules/*.yml`; a missing directory is not an error but then no rule runs).
- Add Alertmanager (none exists) and routes for `notify: page|ticket` labels.
- Mount the dashboards: the existing mount of `./observability/grafana/provisioning` already covers `provisioning/dashboards/` (provider `dashboards.yml` plus the five JSON files); no compose change is required.

## 5. Validation status
`promtool check rules` and `check config` pass for all three rule files (see report). `promtool test rules` passes for `slo-burn-tests.yml`, `aurora-domain-alerts-tests.yml` and `aurora-platform-alerts-tests.yml` (Phase 7, prom/prometheus:v2.55.1). The rules were loaded and evaluated by a live Prometheus in the Phase 7 compose run, where `AuroraApiTargetDown` fired and reached Alertmanager.
