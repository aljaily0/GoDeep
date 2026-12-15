# Telemetry inventory (what the code actually emits)

Snapshot: 2026-12-15, read-only inspection of `backend/`, `aurora/`, `observability/`, root compose files. Line numbers refer to that snapshot. If a signal is not listed here, it does not exist.

## 1. Prometheus metrics

### 1.1 API process (`GET /metrics`, `backend/app/api.py:701-704`; middleware added at `api.py:39`)

| Metric | Type | Labels | Defined | Notes |
|---|---|---|---|---|
| `ai_business_os_http_requests_total` | Counter | `method`, `route`, `status` | `backend/app/observability.py:15-19` | `route` is the FastAPI route **template** (`observability.py:56-57`), e.g. `/api/v1/organizations/{organization_id}/tasks/{task_id}`; unmatched requests get `route="unmatched"`. `status` is the response code as a string; if the downstream app raises, `500` is recorded (`observability.py:50`). |
| `ai_business_os_http_request_duration_seconds` | Histogram | `method`, `route` | `observability.py:20-24` | Default `prometheus_client` buckets (0.005 ... 10 s, +Inf). Series: `_bucket{le}`, `_sum`, `_count`. |
| `python_*`, `process_*` | default collectors | - | `prometheus_client` default registry | Present on Linux containers only for `process_*` (RSS, CPU, fds). Not defined in repo code. |

Cardinality: bounded by (#routes x methods x status codes). The middleware is `BaseHTTPMiddleware` (`observability.py:47`) and wraps `/metrics` and `/health*` as well, so probes show up as routes `/health`, `/health/ready`, `/metrics`.

Because probes are counted, the container healthcheck in `docker-compose.yml:71-72` (calls `/health/ready`) makes `route="/health/ready",status="503"` the only existing database-health signal (`api.py:712-720`: `SELECT 1`, 503 `database_unavailable` on failure).

### 1.2 Worker heartbeat exporter (`backend/worker_metrics_exporter.py`, port 9200; scraped as job `aurora-workers`)

| Metric | Type | Labels | Defined |
|---|---|---|---|
| `aurora_worker_last_seen_timestamp_seconds` | Gauge | `worker_id`, `role`, `host` | `worker_metrics_exporter.py:8-11` |
| `aurora_worker_up` | Gauge | `worker_id`, `role`, `host` | `worker_metrics_exporter.py:12-13`; 1 when `now - last_seen < 60` (`:26`) |

Source is the Redis hash `aurora:workers`, written by `register_worker_heartbeat` (`backend/app/distributed_runtime.py:181-188`, TTL 180 s on the **whole hash**, refreshed by any worker). Consequences: a dead worker's row stays visible (`aurora_worker_up=0`) while any other worker keeps refreshing the hash; when the last worker dies all series disappear after ~180 s. Roles in use: `distributed-worker` (`backend/distributed_worker.py:63`) and `overdue-notification-worker` (`backend/worker.py:41`). Collection errors are swallowed silently (`worker_metrics_exporter.py:36-37`). The outbox relay thread does not heartbeat on its own (`distributed_worker.py:42`), so a dead relay thread in a live worker is invisible.

### 1.3 Third-party exporters in compose

- `oliver006/redis_exporter` (`docker-compose.yml:189`), scraped as job `redis` in `observability/prometheus.yml`. **Single-node stack only**: `observability/prometheus-ha.yml` has no Redis job, and neither compose file has a PostgreSQL, Patroni, HAProxy or node exporter.
- Prometheus itself (`up`, `ALERTS` once rule files are loaded).

### 1.4 Metrics that do NOT exist
Outbox backlog/lag/publish rate/dead letters; audit-chain verification results; kill-switch state or denials; RLS startup-check result; agent execution outcome/reason; tool-gateway denials; approval consume denials by reason; DB pool, replication lag, Patroni leader changes; scheduled-backup success/age; idempotency conflicts. See `required-instrumentation.md`.

## 2. Logs

- API logging is configured by `configure_logging()` (`observability.py:38-45`, called at `api.py:36`): one stdout handler, `JsonLogFormatter` (`observability.py:26-36`) emitting exactly `timestamp` (UTC ISO), `level`, `logger`, `message`, and `exception` when present. **`extra=` fields are dropped**: `api.py:770` (`client_ip`), `api.py:984`, `api.py:1010` (`user_id`) never reach the output. `LOG_LEVEL` env controls the level.
- Workers (`backend/worker.py:14`, `backend/distributed_worker.py:16`, `backend/scheduled_backup.py:13`) use `logging.basicConfig` = plain text, not JSON, no correlation id.
- Correlation id is **not** added to log records. The only place it appears in a log line is inside one message string: `agent_kernel.py:219` (`"agent execution %s (%s) correlation_id=%s: %s"`).
- Collection: Alloy (`observability/alloy-config.alloy`) tails `/var/lib/docker/containers/*/*-json.log` with label `job="docker"` and **no parsing stage**, so Loki stores the Docker envelope (`{"log":"<json>\n","stream":...}`); LogQL must use line filters or `| json | line_format`. Loki is deployed only in the HA stack (`docker-compose.app-ha.yml`; `observability/loki-config.yml`, retention 720h); Grafana gets a Loki datasource only there (`observability/grafana-ha/...`).

Operationally relevant log lines (logger, message, location):

| Event | Logger / level | Location |
|---|---|---|
| Agent execution refused or failed (status, code, correlation id, raw error) | `ai_business_os.agent_kernel` WARNING | `agent_kernel.py:219` |
| Outbox relay iteration failed, backoff seconds | `ai_business_os.outbox_relay` ERROR (exception) | `outbox_relay.py:41` |
| Outbox event dead-lettered after N failed publishes | `ai_business_os.outbox` ERROR | `enterprise_core.py:431-432` |
| Relay advisory-lock release failed | `ai_business_os.outbox` WARNING | `enterprise_core.py:496` |
| RLS not enforced (relaxed envs only warn; strict envs raise and the process exits) | `ai_business_os.rls` WARNING / RuntimeError | `enterprise_core.py:566-575`; invoked at startup `api.py:112-117` |
| Database readiness failed | `app` logger exception | `api.py:718` |
| Failed login | WARNING | `api.py:770` |
| Distributed worker iteration failed | `ai_business_os.distributed_worker` exception | `distributed_worker.py:77` |
| Overdue worker iteration failed | `ai_business_os.worker` exception | `worker.py:49` |
| Scheduled backup verified / failed | `ai_business_os.backup` INFO / exception | `scheduled_backup.py:33`, `:52` |
| Kill switch activated/lifted | **no log line** (see 3) | `aurora/aurora/tool_gateway.py:142-168` |
| Audit chain verification failure | **no log line, no metric**; only the HTTP body of `GET .../audit-events/verify` | `enterprise_api.py:84-86`, `enterprise_core.py:164-185` |

## 3. Business-level signals that live in the database, not in telemetry

- `enterprise_audit_events` (hash chain; columns include `correlation_id`) and `enterprise_audit_heads`; `append_audit_event` at `enterprise_core.py:134-161`; verification at `:164-185`; `before_update`/`before_delete`/bulk-DML guards at `:188-203`.
- `outbox_events` (`models.py:406-421`+): `published_at`, `dead_lettered_at`, `attempts`, `last_error`, `seq`, `correlation_id`. Poison logic `enterprise_core.py:409-433`, relay `:436-503`, loop `outbox_relay.py:17-44`.
- `kernel_agent_executions` (`models.py:440-460`): `status` in `running|succeeded|failed|blocked`, `error` (generic message + correlation id), `trace_id` (kernel execution id).
- `kernel_kill_switches` (`kernel_stores.py:58-61`; columns `scope`, `tenant_id`, `active`, `updated_at`; read at every gateway call: `kernel_stores.py:197-215`, `tool_gateway.py:196-200`). Activation emits an `AgentExecutionEvent(type=KILL_SWITCH)` to the gateway sink (`tool_gateway.py:142-145`) which is not persisted by default. There is **no HTTP endpoint or CLI** in `backend/` that flips a kill switch (searched `kill_global|kill_tenant`: only the gateway library methods exist).

## 4. Correlation and tracing

- Correlation id: pure ASGI `CorrelationIdMiddleware` (`backend/app/problem.py:39-67`) accepts a valid inbound `X-Correlation-ID` (`^[A-Za-z0-9._:-]{8,100}$`, `problem.py:20`) or mints a UUID4, stores it in a ContextVar (`:21`), echoes it in the response header, and includes it in RFC 9457 bodies (`problem.py:70-86`, unhandled 500 handler `:110-121`). It is persisted in `enterprise_audit_events.correlation_id` (`enterprise_core.py:149`) and `outbox_events.correlation_id` (`:232`), and published in the Redis event fields (`:466`). Applies to HTTP only (`scope["type"] == "http"`); workers have none.
- `trace_id` in aurora (`aurora/aurora/agent_contract.py:154,320`; `orchestrator.py:48`) is an application execution id (UUID4 per run), not a W3C trace context. Tool-gateway admin events use `trace_id="-"` (`tool_gateway.py:145`).
- Distributed tracing: **none**. No `opentelemetry`, `traceparent`, span or exemplar anywhere in `backend/` or `aurora/`.

## 5. Platform pieces

- Prometheus config: `observability/prometheus.yml` (jobs `ai-business-os-api` -> `backend:8000/metrics`, `redis`, `aurora-workers`), `observability/prometheus-ha.yml` (API, workers). Both now contain a `rule_files` entry for `/etc/prometheus/rules/*.yml`; the rules directory must be mounted by the compose owner (not done: root compose files were off-limits).
- Grafana: datasource `observability/grafana/provisioning/datasources/datasource.yml` (Prometheus); dashboards provisioned from `observability/grafana/provisioning/dashboards/`.
- `ha/haproxy/` and `ha/redis/` are referenced by `docker-compose.ha.yml:178,262` but the folders did not exist in `ha/` at inspection time (only `ha/patroni/`). Flagged for the HA owner.

## 6. Defects found while inventorying (for the backend owner)

1. `JsonLogFormatter` drops `extra=` fields (`observability.py:26-36`), so security-relevant context (`client_ip`, `user_id`) is silently lost.
2. Workers do not use the JSON formatter and carry no correlation id.
3. `scheduled_backup.py:30-32` writes the checksum file with a literal backslash-n (`f"...\\n"`) instead of a newline, so `sha256sum -c` on that file will not parse as intended.
4. `worker_metrics_exporter.py:36-37` swallows all collection errors with `pass`; a Redis outage yields silently stale/empty metrics (`up` stays 1).
5. Agent execution **failures** return HTTP 201 (`agent_executions_api.py:87`, `status=failed` in the body), so HTTP error-rate SLOs cannot see them.
