# Operations and instrumentation - Increment 5

Scope: tenant kill-switch admin API, bounded Prometheus instrumentation (subset of `docs/04-operations/observability/required-instrumentation.md`),
JSON log formatter, two small defect fixes. Tests: `backend/tests/test_increment5_operations.py`.

## 1. Tenant kill switch API

| Method and path | Permission | Purpose |
|---|---|---|
| `GET /api/v1/organizations/{org}/agent-kill-switch` | `agents.read` | tenant state (+ read-only `global_active`) |
| `PUT /api/v1/organizations/{org}/agent-kill-switch` | `agents.manage` (owner, admin) | activate / deactivate |

```
PUT /api/v1/organizations/7/agent-kill-switch
Authorization: Bearer <jwt>
{"active": true, "reason": "runaway agent, incident INC-123"}      # reason 3..500 chars, no other fields

200 {"scope":"tenant","organization_id":7,"active":true,"previous_active":false,"changed":true,"persistence":"database"}
GET -> {"scope":"tenant","organization_id":7,"active":true,"global_active":false,"persistence":"database"}
```

* Errors are problem+json: 401 unauthenticated, 403 `permission_denied` (manager/operator/viewer; the denial is audited), 404
  `organization_not_found` for non-members, 422 `validation_error` (missing/short reason, unknown fields such as `tenant_id`).
* Idempotent: setting the current state succeeds with `changed:false`, is still audited, and is not counted in the metric.
* Every PUT writes, in ONE transaction on the RLS-scoped request session: the `kernel_kill_switches` row (tenant scope; the
  same row `PgKillSwitchStore` / the ToolGateway read, so every worker sees it on the next tool call), the hash-chained
  audit event `agent.kill_switch.changed` (details: scope, state, previous, changed, reason, persistence) and the outbox event
  `aurora.agent.kill_switch.changed.v1` (aggregate `kill_switch` / `tenant:{org}`). If audit or outbox fails, the state rolls back
  (tested). A WARNING (activate) / INFO (deactivate) log line `tenant kill switch ACTIVATED|deactivated` carries `event`, `scope`,
  `organization_id`, `actor_user_id`, `state`, `changed` as JSON fields.
* `persistence`: `database` when the kernel has PostgreSQL stores (the default on PostgreSQL). With `AURORA_KERNEL_STORE=memory`
  the state lives only in the process-local gateway (`persistence: "process_memory"`, `global_active: null`); it is audited but
  NOT shared between workers/replicas. Do not rely on memory mode in production.
* Enforcement has two points. (1) Run admission (added after UI checkpoint 2): `execute_agent_on_task` reads the global and
  tenant switch (`AgentKernel.kill_switch_scope`, on the RLS-scoped request session in database mode) BEFORE the run starts;
  while either is on, the run is refused: execution row `blocked`, audit `agent.execution.refused` with code
  `kill_switch_active`, HTTP 409 problem `kill_switch_active`, Idempotency-Key released (`tests/test_kill_switch_admission.py`).
  Before this, a run that called no tool completed while the switch was on. (2) The ToolGateway: a run already in flight is
  stopped at its NEXT governed tool call (the switch still does not abort an in-flight pure-computation run).

### Global kill switch: NOT exposed over HTTP (deliberate)
`app/iam.py` has only per-organization roles; no platform-level (cross-tenant) permission exists. Inventing one (or letting an
org owner stop every tenant) would be a weak control, so there is no global endpoint. Global stays break-glass: a platform
operator with database/library access calls `ToolGateway.kill_global/resume_global` or `PgKillSwitchStore.set_global(True)`
(`kernel_kill_switches`, scope `global`, tenant_id `''`). A proper platform role + endpoint is a prerequisite for adding it.
The `GET` shows `global_active` read-only so tenant admins can see why agents are blocked.

## 2. SWE Center 0.2.0 registration
Searched `backend/` (code, scripts, tests, alembic) for `swe_center_manifest`, `SweToolbox`, `swe_pipeline`: **no references**. The
backend never registers or bootstraps the SWE center; the only registration path is `bootstrap_catalog()` over an operator-supplied
`AURORA_AGENT_CATALOG` file. Per instructions nothing was wired in. If the catalog file lists the SWE agent, `bootstrap_catalog`
already registers missing manifests idempotently and never touches ACTIVE/SUSPENDED/DEPRECATED ones (an operator suspension
survives), so a 0.2.0 manifest would register as a new `(agent_id, version)` row without re-activating a suspended 0.1.x one.
Not verified: whether any deployed catalog contains the SWE agent.

## 3. Metrics (all in `app/metrics.py`; no new dependency, `prometheus_client` was already used)
No label is an organization id, user id, task id, execution id, or free text.

| Metric | Type | Labels (closed sets) | Where |
|---|---|---|---|
| `aurora_outbox_unpublished_events` | gauge | - | scrape-time DB collector |
| `aurora_outbox_oldest_unpublished_age_seconds` | gauge | - | scrape-time (0 when empty) |
| `aurora_outbox_dead_lettered_events` | gauge | - | scrape-time (cluster-wide) |
| `aurora_outbox_published_total` | counter | - | `relay_outbox_events_once`, after `published_at` commit |
| `aurora_outbox_publish_failures_total` | counter | `kind` = `transient`, `poison` | `relay_outbox_events_once` |
| `aurora_outbox_relay_loop_failures_total` | counter | - | `outbox_relay.run_relay_loop` |
| `aurora_outbox_relay_last_success_timestamp_seconds` | gauge | - | `run_relay_loop` |
| `aurora_agent_executions_total` | counter | `status` = `succeeded`,`failed`,`blocked` (`other`); `code` = `none`, `agent_not_active`, `permissions_outside_manifest`, `agent_not_registered`, `agent_version_mismatch`, `agent_execution_refused`, `kernel_error`, `agent_execution_failed` (`other`) | `agent_executions_api.run_agent`, recorded AFTER commit |
| `aurora_agent_execution_duration_seconds` | histogram | `status` | same (precheck + kernel run) |
| `aurora_kill_switch_active` | gauge | `scope` = `global` (0/1), `tenant` (number of tenants with an active switch) | scrape-time |
| `aurora_kill_switch_changes_total` | counter | `scope`=`tenant`, `state`=`on`,`off` | kill switch PUT (only real changes) |
| `aurora_rls_check_ok` | gauge | - | `enforce_rls_role` (startup) |
| `aurora_rls_check_problems` | gauge | `problem` = `superuser`,`bypassrls`,`rls_not_forced`,`rls_policy_missing`,`rls_table_missing`,`role_unknown`,`check_failed` (table names stripped) | `enforce_rls_role` |
| `aurora_problem_responses_total` | counter | `code` = stable problem code; no code -> `http_<status>`; regex-checked, max 64 distinct then `other` | `problem_response` (all /api/v1 problem+json) |
| `aurora_db_gauges_scrape_ok` | gauge | - | 0 when the DB-derived gauges could not be read |
| `aurora_worker_exporter_errors_total`, `aurora_worker_exporter_redis_up` | counter, gauge | - | `worker_metrics_exporter.py` |

Design decisions
* **DB gauges at scrape time** (not by the relay): they stay correct when the relay is dead (the exact case they must detect),
  every API replica reports the same cluster-wide number, and they need no new worker endpoint. The query is unscoped (the
  `tenant_isolation` policies allow it for the NOBYPASSRLS app role; tested on PostgreSQL as such a role), has
  `SET LOCAL statement_timeout = 2000`, and results are cached 10 s so scrape storms do not hit the DB. A failing DB never fails
  `/metrics`: gauges are omitted and `aurora_db_gauges_scrape_ok` is 0. The collector is registered by `app/api.py`, not at import of
  `app.metrics`.
* **Relay counters are process-local** and live in the process that relays (the worker). The worker had no scrape endpoint; set
  `AURORA_WORKER_METRICS_PORT` on `distributed_worker.py` to start one (off by default). Compose/Prometheus config was NOT
  changed (out of scope), so until a scrape job targets that port these counters are not collected.
* Agent counters are recorded after the transaction commits; an idempotent replay is not counted. `agent_not_found` (404 before any
  row exists) is not an execution and is visible via `aurora_problem_responses_total{code="agent_not_found"}`.
* `aurora_rls_check_ok` is 1 on non-PostgreSQL databases (the check is a no-op there; only dev/test use them).

### Failed agent runs still return HTTP 201 (unchanged contract)
A run that fails inside the agent returns `201` with `status: "failed"` in the body (blocked runs return 409). The status code
was deliberately NOT changed. HTTP SLO metrics therefore cannot see failures; use
`aurora_agent_executions_total{status="failed"}` (ratio to total) instead. Tested: failed run -> 201, counter +1, no leaked
exception text.

### Log formatter
`JsonLogFormatter` now adds `correlation_id` (when set) and every `extra=` field; non-serializable values are `str()`-ed; extras
cannot overwrite `timestamp/level/logger/message`. Output for plain records is unchanged. Sharing it with `worker.py`,
`distributed_worker.py`, `scheduled_backup.py` (they use `logging.basicConfig`) was NOT done.

## 4. Defects verified
* `scheduled_backup.py`: REAL. `f"...\\n"` wrote a literal backslash-n into the `.sha256` file. Fixed (`\n`); test added.
* `worker_metrics_exporter.py`: REAL. The loop swallowed every exception with `pass`. Now `log.exception`, an error counter and a
  redis-up gauge; test added. (The inner `continue` on malformed heartbeat entries is unchanged.)

## 5. Files
New: `app/metrics.py`, `app/kill_switch_api.py`, `tests/test_increment5_operations.py`, this document.
Changed: `app/api.py` (router + collector registration), `app/agent_kernel.py` (timing, memory-mode kill helpers),
`app/agent_executions_api.py` (record metric), `app/kernel_stores.py` (session-level kill read/write helpers),
`app/enterprise_core.py` (relay + RLS metrics, RLS ERROR log), `app/outbox_relay.py`, `app/problem.py`, `app/observability.py`,
`distributed_worker.py` (optional metrics port), `scheduled_backup.py`, `worker_metrics_exporter.py`.

## 6. NOT done / unverified
* Not done: global kill switch endpoint; kill-switch alert rules and dashboards (`observability/` untouched); `aurora_tool_denials_total`
  (K5, needs aurora gateway hook); audit-chain verification metrics and scheduled verifier (A1-A3); periodic RLS re-check (R4);
  DB pool, backup freshness, OpenTelemetry (D3, D4, section 7); worker log formatter sharing; scrape config for the worker port.
* Unverified: behaviour against a real Prometheus scrape; cardinality under production traffic; SWE catalog contents.

## 7. Tests
Run from `backend/` with `.venv/Scripts/python.exe -m pytest -p no:cacheprovider ...`.
1. New file, SQLite + PostgreSQL 16 (`TEST_DATABASE_URL` set): first run `28 passed, 2 failed, 1 skipped in 637.77s`. The 2 failures
   were a bug in my own test (`test_relay_loop_records_failure_and_last_success`, both params: the session factory raised outside
   the loop's try, existing behaviour). Test fixed, `-k relay_loop` re-run on SQLite + PostgreSQL: `2 passed in 158.12s`. The
   remaining 28 passed in the first run were not re-run (code unchanged since). The 1 skip is the PostgreSQL-only real
   NOBYPASSRLS-role test on its SQLite param (its PostgreSQL param passed).
2. Existing files on SQLite only (`TEST_DATABASE_URL` unset): `tests/test_kernel_integration.py tests/test_increment4_findings.py
   tests/test_cors_headers.py tests/test_observability.py tests/test_scheduled_backup.py` -> `42 passed, 35 skipped in 200.06s`
   (skips = PostgreSQL params needing TEST_DATABASE_URL).
Not run: whole backend suite, `test_persistence_increment4.py` (only its fixture is imported), existing files on PostgreSQL.
