# Required instrumentation (for the backend owner)

Everything below is **missing today** (see `telemetry-inventory.md`). No alert rule or dashboard panel in `observability/` pretends these exist. Metric names are proposals; once implemented, add the rules shown in the last column of each table to `observability/prometheus/rules/`.

Conventions: `prometheus_client` in the same style as `backend/app/observability.py`; labels must be low-cardinality (never `organization_id`, user, correlation id, event id, raw path).

## 1. Outbox relay (spec 21 / ADR-0004 "relay lag must be monitored")

Place in `backend/app/enterprise_core.py` (`relay_outbox_events_once`, `_record_relay_failure`) and `backend/app/outbox_relay.py`. DB-derived gauges are cheapest as a collector callback evaluated at scrape time, but must run **unscoped** (relay role, no RLS org context) and use a short statement timeout.

| ID | Metric | Type | Source | Suggested rule |
|---|---|---|---|---|
| O1 | `aurora_outbox_unpublished_events` | Gauge | `SELECT count(*) FROM outbox_events WHERE published_at IS NULL AND dead_lettered_at IS NULL` | `> 1000 for 10m` warning |
| O2 | `aurora_outbox_oldest_unpublished_age_seconds` | Gauge | `now() - min(created_at)` of the same set (0 when empty) | `> 60 for 5m` warning, `> 300 for 5m` page (relay lag SLO) |
| O3 | `aurora_outbox_dead_lettered_events` | Gauge | `count(*) WHERE dead_lettered_at IS NOT NULL` (cluster-wide) | `> 0` ticket (poison event), `increase > 0` page |
| O4 | `aurora_outbox_published_total` / `aurora_outbox_publish_failures_total{kind="transient\|poison"}` | Counter | increment in `relay_outbox_events_once` / `_record_relay_failure` | publish rate zero while O1 > 0 |
| O5 | `aurora_outbox_relay_loop_failures_total` and `aurora_outbox_relay_last_success_timestamp_seconds` | Counter / Gauge | `outbox_relay.py:37-41` (exception branch and success branch) | `time() - last_success > 120` page (detects dead relay thread inside a live worker) |
| O6 | `aurora_outbox_relay_lock_held` | Gauge (0/1) | result of `pg_try_advisory_lock` (`enterprise_core.py:455-458`) | no relay holding the lock for 5m |

Workers must expose these on a scrape endpoint: `distributed_worker.py` currently has no `/metrics` server (only the Redis-hash exporter exists).

Interim SQL for operators is in `runbook-outbox-relay-stuck.md`.

## 2. Audit chain verification (spec 15)

`verify_audit_chain` (`enterprise_core.py:164-185`) is only reachable on demand through `GET /api/v1/organizations/{id}/audit-events/verify` and its result (`valid:false`) is a 200 body.

| ID | Metric | Type | Notes |
|---|---|---|---|
| A1 | `aurora_audit_chain_verifications_total{result="valid\|invalid\|error"}` | Counter | increment in the verify endpoint and the scheduled verifier |
| A2 | `aurora_audit_chain_last_verified_timestamp_seconds` | Gauge | per process; scheduled job per organization is better done as a loop that exports only aggregates (`..._invalid_organizations` gauge) |
| A3 | A **scheduled verifier job** (new worker role, runs `verify_audit_chain` for each organization, hourly) | - | Without it nobody verifies unless a human calls the endpoint |

Rules: `increase(aurora_audit_chain_verifications_total{result="invalid"}[5m]) > 0` -> page (see `runbook-audit-chain-verification-failure.md`); `time() - last_verified > 7200` -> ticket. Also log an ERROR line with organization id, `first_invalid_seq` and reason when invalid.

## 3. Agent kernel outcomes and kill switch (spec 15/21)

Place in `agent_kernel.py` (`execute_agent_on_task`, `_public_error`) and the tool gateway wrapper.

| ID | Metric | Type | Notes |
|---|---|---|---|
| K1 | `aurora_agent_executions_total{status="succeeded\|failed\|blocked", code=<bounded enum>}` | Counter | `code` is the bounded `_code_for_block` set (`agent_not_active`, `permissions_outside_manifest`, `agent_not_registered`, `agent_version_mismatch`, `agent_execution_refused`, `kernel_error`) - never free text |
| K2 | `aurora_agent_execution_duration_seconds{status}` | Histogram | around `kernel.run` (`agent_kernel.py:424`) |
| K3 | `aurora_kill_switch_active{scope="global\|tenant"}` | Gauge | read `kernel_kill_switches` at scrape time (`scope='global'` -> 0/1; tenant -> number of active tenants, not tenant ids) |
| K4 | `aurora_kill_switch_changes_total{scope,state="on\|off"}` | Counter | in the admin path calling `ToolGateway.kill_global/kill_tenant` |
| K5 | `aurora_tool_denials_total{code="kill_switch\|not_allowed\|unregistered\|definition_changed"}` | Counter | `aurora/aurora/tool_gateway.py` deny path (`:196-200`), exposed through the backend |
| K6 | Operational path to flip the kill switch | - | **No HTTP endpoint or CLI exists** (`kill_global/kill_tenant` are library calls). Add an authenticated, permissioned, audited admin endpoint (audit event `agent.kill_switch.changed` via `append_audit_event`, plus an ERROR/WARNING log line) |

Rules: `aurora_kill_switch_active == 1` -> page/notify (any activation is an incident until acknowledged); `sum(rate(aurora_agent_executions_total{status="blocked"}[10m])) / sum(rate(aurora_agent_executions_total[10m])) > 0.2 for 15m`; `status="failed"` ratio similarly. Meanwhile failed executions return HTTP 201, invisible to HTTP SLOs.

## 4. RLS / security configuration

`enforce_rls_role` (`enterprise_core.py:552-575`) runs at startup (`api.py:112-117`); in strict environments a violation aborts startup.

| ID | Metric | Type | Notes |
|---|---|---|---|
| R1 | `aurora_rls_check_ok` | Gauge (0/1) | set in `enforce_rls_role`; relaxed environments export 0 with the problem list as a log field |
| R2 | `aurora_rls_check_problems{problem="superuser\|bypassrls\|rls_not_forced\|rls_policy_missing\|rls_table_missing\|check_failed"}` | Gauge | bounded problem classes (strip the table name) |
| R3 | Structured ERROR log with the full problem list before raising `RuntimeError` | - | Today the failure is only an uncaught exception at startup |
| R4 | Periodic (not only startup) re-check (e.g. every 5 min) | - | A role can be altered to SUPERUSER/BYPASSRLS after startup and nothing notices |

Rules: `aurora_rls_check_ok == 0 for 1m` -> page. Today a strict-environment failure shows up only as `up{job="ai-business-os-api"} == 0` (alert `AuroraApiTargetDown`) plus a crash-looping container.

## 5. Data stores

| ID | What | Notes |
|---|---|---|
| D1 | `postgres_exporter` (or Patroni's `/metrics` on `:8008` plus a HAProxy exporter) added to compose and `prometheus*.yml` | Needed for `pg_up`, connections vs `max_connections`, replication lag, `patroni_*` leader/role, WAL archive failures, oldest transaction, deadlocks |
| D2 | `redis_exporter` job in `observability/prometheus-ha.yml` plus Sentinel visibility (`redis_sentinel_*`, `sentinel masters`) | The HA stack has no Redis metrics at all; `AuroraRedisDown` cannot fire there |
| D3 | `aurora_db_pool_*` gauges from SQLAlchemy `engine.pool` (size, checked out, overflow) | `backend/app/db.py:9` |
| D4 | Backup freshness: `aurora_backup_last_success_timestamp_seconds` / `aurora_backup_last_size_bytes` from `scheduled_backup.py:33` (file textfile or a pushgateway-free exporter) | Alert `time() - ... > 2 * BACKUP_INTERVAL_SECONDS`. Today a failing scheduled backup is only an ERROR log (`scheduled_backup.py:52`) |
| D5 | Fix `worker_metrics_exporter.py:36-37` (silent `pass`): export `aurora_worker_exporter_errors_total` and a `aurora_worker_exporter_redis_up` gauge | |

Optional interim for O1-O3/K3: a `postgres_exporter` `queries.yaml` with these SQL statements (tables/columns are real; the exporter is not deployed):
`SELECT count(*) FILTER (WHERE published_at IS NULL AND dead_lettered_at IS NULL) AS unpublished, count(*) FILTER (WHERE dead_lettered_at IS NOT NULL) AS dead, coalesce(extract(epoch FROM now() - min(created_at) FILTER (WHERE published_at IS NULL AND dead_lettered_at IS NULL)),0) AS oldest_age FROM outbox_events` and `SELECT scope, (active)::int AS active FROM kernel_kill_switches`. The exporter role needs a way past RLS for these tables (owner role or a dedicated read-only BYPASSRLS monitoring role); this must be a conscious decision because the application role must stay NOBYPASSRLS.

## 6. HTTP layer improvements

- H1: Also record `aurora_http_requests_in_flight` (Gauge) and use a pure-ASGI middleware instead of `BaseHTTPMiddleware` (`observability.py:47`), which buffers streaming responses.
- H2: Exclude `/metrics` and `/health*` from the SLI route groups or label them (currently they are counted but the SLO rules only select `/api/...` routes, so no change is needed for the rules).
- H3: Add a bounded `problem_code` counter: `aurora_problem_responses_total{code}` for RFC 9457 codes (`permission_denied`, `approval_*`, `idempotency_*`, `validation_error`, `internal_error`) from `problem_response` (`problem.py:70-86`). Gives approval-denial and idempotency-conflict visibility without parsing logs.
- H4: Make the JSON log formatter include `extra` fields, `correlation_id` (from `problem.get_correlation_id()`), `service`, and share it with the workers (`worker.py:14`, `distributed_worker.py:16`, `scheduled_backup.py:13`).

## 7. OpenTelemetry (ADR-0010)

Exact backend changes (none were made by the observability agent):

1. `backend/requirements.txt`: add `opentelemetry-api`, `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-grpc`, `opentelemetry-instrumentation-fastapi`, `-sqlalchemy`, `-psycopg`, `-redis`, `-logging` (pin versions together).
2. New `backend/app/telemetry.py` with `configure_tracing(service_name)`: `Resource(service.name, service.version=app.version, deployment.environment=settings.environment)`, `TracerProvider` + `BatchSpanProcessor(OTLPSpanExporter())`, endpoint from standard env `OTEL_EXPORTER_OTLP_ENDPOINT` (default `http://otel-collector:4317`), disabled when `OTEL_SDK_DISABLED=true`. Must never raise at import/start (catch and log).
3. Call it from `app/api.py` right after `configure_logging()` (`:36`), instrument FastAPI with `excluded_urls="/metrics,/health,/health/ready"`, SQLAlchemy engine (`app/db.py:9`) with `enable_commenter=False` and without statement capture, and the Redis client (`distributed_runtime.redis_client`, `distributed_runtime.py:35`). Call it too from `worker.py`, `distributed_worker.py` and `scheduled_backup.py` with distinct `service.name`.
4. In `CorrelationIdMiddleware` (`problem.py:45-67`): after setting the ContextVar, `trace.get_current_span().set_attribute("aurora.correlation_id", cid)`; in the log formatter add `trace_id`/`span_id` from the current span context.
5. Manual spans: `outbox.relay_batch` (attributes: batch size, published, dead-lettered; link to originating `traceparent`), `audit.verify_chain` (attribute `checked`, `valid`), `agent.run` around `kernel.run` (`agent_kernel.py:424`, attributes `agent_id`, `status`, `code`), `rls.startup_check`.
6. Outbox: add a nullable `traceparent` column to `outbox_events` (new Alembic migration; RLS policy unchanged) written by `enqueue_outbox_event` (`enterprise_core.py:223-236`) and carried in the Redis event fields (`:463-466`) so consumers can create a linked span.
7. Never put request bodies, agent payloads, prompts, `Authorization`, cookies or SQL text into span attributes (the collector deletes the common ones as a second line of defence).
8. Enable exemplars on the two HTTP metrics (`prometheus_client` supports `observe(value, exemplar={...})` with OpenMetrics exposition) so slow buckets link to traces.
