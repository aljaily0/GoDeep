# Persistence and deployment security - Increment 4

Closes I2B-1 (the application role must not bypass Row-Level Security) and moves the aurora kernel's state
(ports from `aurora/aurora/ports.py`) from process memory to PostgreSQL.

## 1. Database role split

| Role | Used by | Privileges |
|------|---------|------------|
| owner (`POSTGRES_USER=aurora`, password `POSTGRES_PASSWORD`) | `migrate`, `db-provision`, `backup` | owns the schema; runs Alembic and pg_dump |
| app (`AURORA_APP_DB_USER`, default `aurora_app`, password `AURORA_APP_DB_PASSWORD`) | `backend`, `worker`, `distributed-worker` | `NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION`; `SELECT/INSERT/UPDATE/DELETE` on tables, `USAGE/SELECT` on sequences; no DDL; no access to `alembic_version` |

Audit trail: `REVOKE UPDATE, DELETE, TRUNCATE ON enterprise_audit_events` from the app role (append-only, on top of
the triggers of 0023). `enterprise_audit_heads` keeps `UPDATE` (the head advances on every append, so it cannot be
revoked) but loses `DELETE, TRUNCATE`; tail truncation stays detectable through the head and the triggers.

Mechanism: `backend/db/provision_app_role.sql` (in the backend image, psql 16 is already installed). It is idempotent,
reads the role name and password from the environment (`\getenv`, nothing on argv, nothing in the file), and also sets
`ALTER DEFAULT PRIVILEGES` so tables created by later migrations are usable by the app role. Compose runs it as the
one-shot service `db-provision` (owner credentials) after `migrate` and before `backend`/`worker`/`distributed-worker`
(`depends_on: service_completed_successfully`) on EVERY `up`, in `docker-compose.yml` and `docker-compose.app-ha.yml`.
It refuses to run without `AURORA_APP_DB_PASSWORD`, or if the app role equals the owner. Because the role is created
by a run-every-deploy step and not by a Postgres init script (those only run on an empty volume), the same path serves
new and existing deployments. `docker-compose.ha.yml` (Patroni cluster only) is unchanged: the HA app stack
provisions through `docker-compose.app-ha.yml`.

With `ENVIRONMENT=production` the existing startup check (`enforce_rls_role`) now passes for the app role and still
refuses to start if someone points the app back at a superuser.

### Upgrading an existing deployment (volume initialised with the old superuser)
1. Add to the root `.env` (and `.env.ha` when using the HA stack): `AURORA_APP_DB_USER=aurora_app` and a new
   URL-safe hex `AURORA_APP_DB_PASSWORD` (different from `POSTGRES_PASSWORD`, which stays the owner).
2. `docker compose up -d --build` (or `-f docker-compose.app-ha.yml`). Order: `migrate` (adds 0027) -> `db-provision`
   (creates/updates the role and grants) -> app services restart with the new `DATABASE_URL`. No data migration, no
   volume re-init. Rollback: set `DATABASE_URL` back to the owner in the compose file (RLS is then bypassed again).
3. Verify: `docker compose logs db-provision` ends with a row `aurora_app | f | f`; the backend starts in production
   (the RLS role check would otherwise abort it).
Manual equivalent (no compose), as the owner role:
`AURORA_APP_DB_USER=aurora_app AURORA_APP_DB_PASSWORD=... psql "$OWNER_URL" -v ON_ERROR_STOP=1 -f backend/db/provision_app_role.sql`.
Other tools that connect with the old superuser credentials (ad-hoc psql, external dashboards) keep working; only the
application services changed. Backups still run as the owner (pg_dump needs it and must see all rows).

Not done: the Patroni bootstrap (`ha/patroni`) still creates `aurora` as the owner; restricting the `postgres`
superuser and the replication user is an infrastructure task outside this change.

## 2. End-to-end RLS proof
`tests/test_persistence_increment4.py::test_pg_http_requests_as_nosuperuser_role_and_db_enforced_isolation`: the
`/api/v1` app (TestClient) runs with `get_db` bound to the NOSUPERUSER NOBYPASSRLS role on PostgreSQL. Real HTTP calls
create tasks, approvals, audit events and agent executions for two tenants. Then a session of the same role, scoped to
org A, queries with org B's id (the "app-layer filter forgotten" case): 0 rows in `tasks`, `enterprise_approvals`,
`enterprise_audit_events`, `kernel_agent_executions`; cross-tenant UPDATE/DELETE affect 0 rows; INSERT of a task and a
forged audit event into B are rejected by the policy; UPDATE/DELETE/TRUNCATE on the audit table are `permission denied`;
`rls_role_problems` is empty and `enforce_rls_role(..., "production")` passes for the role (and raises for the
superuser test login).

Honest limits: RLS keeps the 0024 convention "setting unset = unrestricted" (legacy routes, workers, relay), so it
protects `/api/v1` request sessions and the kernel stores' tenant operations, not legacy code paths.

## 3. PostgreSQL-backed kernel state (`app/kernel_stores.py`, migration `0027_kernel_state_stores`)
| Port | Table | Concurrency | Tenant scope / RLS |
|------|-------|-------------|--------------------|
| `ManifestStore` | `kernel_manifests` | optimistic CAS on `row_version`: `get` stamps the record, `put` updates `WHERE row_version = stamp`; a stale writer gets `StoreConflictError`; duplicate insert also | platform-wide, no RLS (port has no tenant) |
| `GrantStore` | `kernel_autonomy_grants` | atomic upsert, `row_version` incremented | platform-wide |
| `KillSwitchStore` | `kernel_kill_switches (scope, tenant_id)` | atomic upsert; no caching, every check reads the DB (a switch set on worker A is seen by worker B on its next call) | RLS: tenant rows only for that tenant; global row readable by all, writable only without a tenant scope |
| `ToolPinStore` | `kernel_tool_pins` | `INSERT .. ON CONFLICT DO NOTHING`: first pin wins, never silently rewritten (the in-memory default overwrites; this is stricter) | platform-wide |
| `TenantAllowlistStore` | `kernel_tenant_allowlists` | atomic upsert; empty list stored distinct from "no list" | RLS on `tenant_id` |

Tenant operations set the transaction-local `app.current_org_id` to that tenant, so a buggy caller still cannot read
or write another tenant's row under the app role. Tables are declared on a private `MetaData` (not `Base`) so the
legacy `create_all()` migrations never create them; 0027 does (reversible: `downgrade` drops them).

Wiring (`app/agent_kernel.py`): `build_default_kernel()` uses `default_kernel_stores()`:
`AURORA_KERNEL_STORE=auto` (default) = PostgreSQL when `DATABASE_URL` is PostgreSQL, in-memory on SQLite;
`memory` forces in-memory; `postgres` requires PostgreSQL. `AgentKernel(stores=...)` builds every per-tenant
`ToolGateway` on the shared pin/allow-list/kill-switch stores. `bootstrap_catalog()` makes the `AURORA_AGENT_CATALOG`
load idempotent: missing manifests are registered, those before ACTIVE are advanced, ACTIVE/SUSPENDED/DEPRECATED are
never touched (an operator suspension survives restart); a lost CAS race against a concurrently starting worker is
re-read and re-evaluated.

Caller contract: the registry does lock-free read-modify-write, so under contention an operation can raise
`StoreConflictError` (or `RegistryError`/`IllegalTransitionError` for an already-applied transition) - nothing is lost, the caller retries.
The registry code is in aurora and was not changed.

### Gaps (aurora not edited)
* Budget ledgers (`ExecutionGuard(per_task_ledger=True, tenant_budgets=...)`, the `_children` map, live `GuardSession`
  counters) have NO port in `ports.py`, so they remain in process memory and reset on restart / are per worker. A
  `LedgerStore` port in aurora (atomic `debit(key, steps, cost) -> bool` with caps) is required before they can be
  persisted; a naive adapter would also be a read-modify-write race.
* `EventSink`: kernel events are already persisted by the backend adapter (audit + outbox); no change.
* Tool objects themselves are process-local by design; only pins and allow-lists persist.
* Catalog drift: if a persisted manifest differs from the catalog file, `bootstrap_catalog` does not overwrite it
  (new content needs a new version).
* The per-tenant gateway cache in `AgentKernel` is per process, but holds no state besides tool objects.

## 4. Tests
`tests/test_persistence_increment4.py` (SQLite: round trip, CAS, bootstrap idempotency, gateway wiring and pin survival;
PostgreSQL: restart survival in a separate Python process, 6-way racing transition and registration (exactly one
winner), 8 distinct concurrent registrations (none lost), 10-way upserts (version counts every write), kill switch
across two engines/pools, allow-list tenant isolation, role + RLS end-to-end and RLS on the new tables for the app role).
The test role is created with exactly the grants of `provision_app_role.sql` (psql meta-commands are not available from
the test process); the script itself was run by hand against the disposable test server (see the report).
Command: `TEST_DATABASE_URL=<disposable pg> python -m pytest tests/test_persistence_increment4.py tests/test_migration_chain.py tests/test_kernel_integration.py`.

## 5. Verifier increment-3 findings (docs/03-validation/increment-reviews/INCREMENT_3_REVIEW.md)
Tests: `tests/test_increment4_findings.py` (SQLite + PostgreSQL where it matters). Migration `0028_outbox_sequence_deadletter`.

| Finding | Status | What was done |
|---------|--------|---------------|
| I3B-1 two-person rule | FIXED | `HumanApprovalVerifier` now checks real evidence: operation, grantor (`decided_by`) is not the approver/consumer and not a producer, approver is not a producer. Producers = the agent and the run's requester. `check_result_grantor` refuses at GRANT time (`403 producer_cannot_grant`, audited). Residual: two accounts controlled by one human cannot be detected by RBAC; needs identity-level uniqueness or an approver pool. The requester of the approval may still be the consumer (a distinct human from grantor and producer). |
| I3B-2 generic consume burns agent approval | FIXED | `/approvals/{id}/consume` refuses operations under `agent.result.` (`403 operation_reserved`); only `approve-result` consumes them. |
| I3B-3 idempotency without reservation | FIXED | `idempotency_reserve` inserts a pending record (status 0) under the unique constraint and commits BEFORE the run; duplicates get 409 `idempotency_in_progress`; completion stores the response with the run's rows; any failure/refusal releases it; a reservation older than 15 min (crashed request) is taken over by compare-and-swap. PostgreSQL test: two concurrent identical requests run the agent body once. |
| I3B-4 relay advisory lock | FIXED | The lock connection is probed (`SELECT 1`) before every publish: if it died the relay stops (prefix already published is marked); acquisition is inside the try; any unlock failure invalidates the connection so it never returns to the pool holding the lock. PostgreSQL tests kill the lock backend mid-batch and inject an unlock failure. Not tested: PgBouncer transaction pooling (session advisory locks are invalid there; none shipped). A tiny window between the probe and `xadd` remains (at-least-once, consumers dedupe on `event_id`). |
| I3B-5 ordering and poison events | FIXED | Relay orders by `outbox_events.seq` (PostgreSQL sequence assigned at insert) then `(created_at, id)`; non-transient publish errors count per event (`attempts`, `last_error`) and at 5 the event is dead-lettered (`dead_lettered_at`, logged at ERROR, kept for operators) so it no longer blocks other tenants; Redis connection/timeout errors never count. Residual: sequence order is insert order, not commit order, across concurrent transactions of DIFFERENT aggregates (per-aggregate order holds under the aggregate row locks). No alerting metric for dead letters yet. |
| I3B-6 RLS check fails open | FIXED | Only `test/development/dev/local` (trimmed, case-insensitive) are relaxed; `staging`, `live`, `prd`, ` production`, empty or unknown are strict. In strict mode the app refuses to start if the role bypasses RLS, if RLS is not enabled+forced or the `tenant_isolation` policy is missing on a protected table, or if the check cannot complete (DB unreachable). `validate_production_settings` (secrets/CORS) still keys on `production`/`prod` only - NOT changed. |
| I3B-7 ledgers not wired | FIXED (in process memory) | One long-lived `ExecutionGuard` per tenant (`AgentKernel._guard`) with `per_task_ledger` and `tenant_budgets` (`AURORA_TENANT_MAX_STEPS`, default 5000; `AURORA_TENANT_COST_BUDGET`, default 1000). The guard's sink and requester policy route to the run in progress via context variables (still exact principal + tenant per run). The aurora task id is now deterministic per (tenant, backend task), so repeated runs of one task share one account. Ledgers are per process and reset on restart; aurora has no ledger port, so they cannot be persisted without an aurora change. Payload size caps and per-org rate limits were NOT added. |
| Legacy `/api/companies/{id}/agents/{id}/run` | GATED, NOT REMOVED | `ALLOW_LEGACY_AGENT_RUN` (unset = on outside production, OFF in production; set explicitly to override). Every attempt/denial is audited (`agent.legacy_run_attempt` / `agent.legacy_run_denied`). MIGRATION BACKLOG: move callers to `/api/v1/organizations/{id}/agent-executions`, then delete the endpoint. |
| I2B-10 blank title | FIXED | `TaskCreateIn.title` is stripped before the length check. |
| I2A-13 raw exception text | FIXED (backend) | The API and audit show a generic message, the exception TYPE and `correlation_id`; raw text goes to the server log only. Legacy `agent_executions.error_message` stores the type only. `BaseException` from an agent (`SystemExit`, `CancelledError`) is recorded as `kernel_error` instead of a 500. |
| SQLite `test_default_kernel_runs_real_catalog_agent_governed` | FIXED | The test sets `AURORA_KERNEL_STORE=memory` (the default store is PostgreSQL when `DATABASE_URL` is PostgreSQL even if the test uses SQLite). `build_default_kernel` itself works on SQLite (in-memory) and fails loudly on an unmigrated PostgreSQL (missing `kernel_*` tables). |

Existing-deployment upgrade addition: `alembic upgrade head` also applies 0028 (adds `seq` with a backfill in
`(created_at, id)` order, plus `attempts`, `last_error`, `dead_lettered_at`); `db-provision` grants the new sequence
automatically (default privileges). Aurora API changes noted by the coordinator (`ToolGateway.caller`,
`ReleaseController`, `DecisionLedger`, `is_agent_principal`) are not used by `backend/app`; the adapter's principals
(`user:<id>`, `service:<name>`, `agent:<id>`) are unaffected.
