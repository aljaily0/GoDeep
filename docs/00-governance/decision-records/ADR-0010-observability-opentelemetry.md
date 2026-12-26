# ADR-0010: Observability strategy - Prometheus metrics, OpenTelemetry traces/logs, Tempo and Loki

- Status: Proposed
- Date: 2026-12-15
- Related: ADR-0003 (correlation ids), ADR-0004 (outbox relay lag must be monitored), ADR-0006 (trust plane fail-closed); `docs/04-operations/observability/telemetry-inventory.md`, `docs/04-operations/observability/required-instrumentation.md`, `observability/otel-collector-config.yml`

## Context
Measured today (see the inventory, with file:line references):
- Metrics: exactly two API metrics (`ai_business_os_http_requests_total`, `ai_business_os_http_request_duration_seconds`) plus two worker-heartbeat gauges. Nothing for the outbox relay, audit chain, kill switches, RLS check, agent refusals or databases.
- Logs: a JSON formatter exists only for the API process; workers use `logging.basicConfig` (plain text). The formatter drops `extra=` fields, so `client_ip`/`user_id` passed in `log.warning(..., extra=...)` are never emitted. Correlation id is a ContextVar (`problem.py:21`) and an `X-Correlation-ID` header, but it is not added to log records except inside one kernel log message.
- Tracing: none. `trace_id` in the agent kernel is an application-level execution id (`agent_contract.py`), not a W3C trace; `correlation_id` is stored in audit and outbox rows.
- Pipeline: Alloy tails Docker json-file logs into Loki with no parsing stage; Prometheus scrapes the API and worker exporter; Grafana has a Prometheus datasource (and Loki only in the HA stack). No Tempo/Jaeger/collector.

## Decision
1. **Metrics stay on Prometheus** (`prometheus_client`, pull). Do not duplicate HTTP metrics through OTLP. New domain metrics (outbox, audit verify, kill switch, RLS, agent outcomes) are added with `prometheus_client` in the same style (low-cardinality labels: never tenant id, user id, correlation id or raw path).
2. **Traces use the OpenTelemetry SDK in the backend and workers**, exported by OTLP to an **OpenTelemetry Collector** (`observability/otel-collector-config.yml`), which tail-samples (all errors, all traces slower than 1s, 10% of the rest), redacts sensitive attributes and forwards to **Grafana Tempo** (chosen over Jaeger because the stack already uses Grafana + Loki + Prometheus and Tempo needs only object/filesystem storage; the collector makes the backend swappable).
3. **Logs**: structured JSON on stdout everywhere (API and workers share one formatter), carrying `correlation_id`, `trace_id`, `span_id` and `service.name`. Collection by Alloy (or the collector `filelog` receiver) into **Loki**; Alloy gets a `loki.process` docker-format stage so the JSON body is parsed instead of being wrapped in the Docker envelope.
4. **Correlation**: `correlation_id` (ADR-0003) remains the business key persisted in audit/outbox rows. It is attached to every span as the attribute `aurora.correlation_id` and to every log record. The W3C `traceparent` header is accepted and propagated; `traceparent` of an inbound request is stored in the outbox row so a consumer can continue the trace after the relay (span link, not parent, because delivery is asynchronous and at-least-once).
5. **Tenant safety**: `organization_id` is allowed as a span/log attribute (high-cardinality is fine in traces/logs) but is **forbidden as a Prometheus label**. Exemplars (trace id on histogram buckets) are enabled so a slow bucket links to a trace without adding labels.
6. **Data protection**: the collector deletes `authorization`, `cookie`, `set-cookie`, `x-api-key`, `db.statement` and `url.query` attributes. Request/response bodies, agent payloads and prompt text are never captured as attributes.
7. **Failure policy**: telemetry must never affect request handling. Exporters are asynchronous and bounded; collector outage means dropped telemetry, not failed requests. Telemetry is not part of the trust plane and cannot approve or deny anything (ADR-0006).
8. **Rollout order**: (a) shared JSON logging with correlation id in workers and API, (b) missing Prometheus domain metrics and the alerts that depend on them, (c) OTel SDK auto-instrumentation (FastAPI, SQLAlchemy, psycopg, redis) with manual spans for outbox relay iteration, audit-chain verify and kernel runs, (d) Tempo and the collector in compose.

## Alternatives considered
- Jaeger: fine, but another UI and a separate storage story; Tempo integrates with Grafana exemplars and Loki derived fields.
- Everything through OTLP including metrics: rejected for now; the Prometheus pipeline, dashboards and alert rules already exist and are validated.
- Vendor SaaS APM: out of scope; the organization has not chosen one. The collector keeps the option open.

## Consequences
+ One correlation story across API, outbox, worker and logs; slow/failed requests are explorable end to end.
+ Alert rules keep working unchanged; new alerts become possible once metrics exist.
- New runtime dependencies (`opentelemetry-*`) and three new components (collector, Tempo, optionally Alloy changes) to operate and size.
- Tail sampling needs collector memory proportional to `num_traces`; the config bounds it (`memory_limiter`, `num_traces`).
- Until step (b) is done, outbox lag, audit-verify failures, kill-switch activations, RLS check results and agent refusal reasons remain unobservable as metrics (documented, no placeholder dashboards).

## Not decided here
Retention periods, sampling rates beyond the defaults above, SLO targets and RTO/RPO. These need organizational input; defaults in the repo are marked as proposals.
