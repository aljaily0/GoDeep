# Execution identity and trace propagation (migration 0049)

Traceability only. No workflow behaviour changed. See also ADR-0010 (observability) and ENGINEERING_EXECUTION.md.

## Identity fields on `kernel_agent_executions`

| Column | Meaning | Set for |
|---|---|---|
| `workflow_instance_id` (String 160, indexed) | durable-workflow instance: `eng:{task}:{execution}` (analysis), `exe:{task}:{execution}` (governed execution) | engineering analysis and execution rows; NULL for inline agent runs |
| `policy_version` (String 40) | policy version in force at creation: `iam.v1` (`CURRENT_POLICY_VERSION`, the tenant IAM/approval policy) | every new row |
| `correlation_id` (String 64) | `X-Correlation-ID` of the creating HTTP request (truncated to 64) | every new row created through the API |
| `trace_id` (existing) | valid inbound W3C `traceparent` trace id for new engineering rows, else a random uuid4 hex | unchanged for inline agent runs |

The kernel governance config value `policy/v1` (`GovernanceConfig.policy_version`, aurora kernel) is a different constant and is not recorded here.
Old rows: the migration backfills only `workflow_instance_id` for engineering rows that have a task id; `policy_version` and `correlation_id` are never guessed (NULL).

## Propagation

* HTTP: `CorrelationIdMiddleware` accepts a sane `X-Correlation-ID` or mints one, echoes it, and exposes it via `get_correlation_id()`. A valid `traceparent` (version `00`, 32-hex non-zero trace id, 16-hex non-zero parent id, 2-hex flags) is exposed via `get_trace_id()`; malformed values are ignored and never echoed.
* Workers: `correlation_scope(value)` binds the correlation id per unit of work and always restores the previous value. The engineering worker uses the execution row's `correlation_id` (fallback: a fresh `wrk-<uuid>`); the software worker uses a fresh `wrk-` id per pass. Audit and outbox rows written by worker activities therefore carry a correlation id.
* Logging: every worker entrypoint uses the API's `JsonLogFormatter` through `configure_worker_logging()`; `correlation_id` is included while a scope is bound.

## Not implemented

OpenTelemetry spans, exporters and the OTel SDK are NOT implemented or installed. Only the W3C trace id is carried as an identifier; no `traceparent` is emitted or propagated to downstream services.
