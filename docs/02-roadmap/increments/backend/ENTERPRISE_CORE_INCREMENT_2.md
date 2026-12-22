# Enterprise Core - Increment 2 (backend)

Scope: Phase 0 test foundation on real PostgreSQL, outbox reconciliation, authorization wiring, tasks API,
Row-Level Security, and fixes for the independent verifier's increment-1 findings (docs/03-validation/increment-reviews/INCREMENT_1_REVIEW.md).

## Phase 0 - tests on real PostgreSQL
- `tests/conftest.py`: `TEST_DATABASE_URL` points at a disposable PostgreSQL server; a scratch database is created,
  migrated with Alembic to head and dropped per session (`pg_migrated_url`, `pg_engine` fixtures). Tests skip without it.
- `tests/test_enterprise_core.py` now runs every test on SQLite AND PostgreSQL; `test_authz_integration.py` uses the same
  fixture (its old SQLite-era `connect_args`/`StaticPool` against a `postgresql+psycopg://` URL was broken).
- `test_migration_chain.py` fresh-upgrade test: upgrade head, downgrade to `0021_iam_sessions_mfa`, upgrade head again.
- Real defects found by running on PostgreSQL (all fixed):
  1. `alembic_version.version_num` is `VARCHAR(32)`; revision `0004_ai_ceo_agent_task_assignment` is 33 chars, so a fresh
     `alembic upgrade head` never worked. `alembic/env.py` now creates/widens it to `VARCHAR(255)` (PostgreSQL only).
  2. Migrations 0001-0003 call `Base.metadata.create_all()`, so on a fresh database `0022` hit `DuplicateTable`.
     `0022` now only creates missing tables (guard) and always (re)creates the trigger.
  3. `requirements.txt` last line had a literal `\n` suffix (fixed).
- CI: `.github/workflows/backend-tests.yml` has a `postgres:16` service and `TEST_DATABASE_URL`/`DATABASE_URL` (CI-only password).

## Outbox reconciliation (task 2 / B5)
Two mechanisms existed: `distributed_outbox` (job-bound, raw psycopg, SKIP LOCKED relay to Redis Streams) and the
new `outbox_events` (tenant/aggregate-bound domain events, no relay). Decision: they are not merged into one table
(different aggregate model, tenant column, versioned event names), but they now share ONE transport and relay
semantics: `enterprise_core.relay_outbox_events_once(db, redis_client)` claims unpublished `outbox_events` with
`FOR UPDATE SKIP LOCKED`, `XADD`s them to the existing `distributed_runtime.EVENT_STREAM` (`aurora:events`) and sets
`published_at`. At-least-once; consumers dedupe on `event_id`. `distributed_outbox` keeps dispatching jobs to
`aurora:jobs` unchanged. NOT done: no scheduler/worker loop calls the relay yet (call it from `worker.py` /
`distributed_worker.py` in the next increment); legacy `audit_logs` is not migrated into the chain.

## Authorization wiring (task 3)
`enterprise_core.build_tenant_dependencies(current_user)` returns `(tenant, require_permission)`.
`require_permission("x")` resolves the tenant (non-member -> 404, deliberately NOT audited so outsiders cannot write into
another organization's chain), evaluates `app.iam.authorize`, appends `authz.allow` / `authz.deny`
(permission, reason, role, method, path) to the hash-chained audit, commits it, then returns the context or raises 403.
Used on every `/api/v1` route (audit, approvals, tasks). Cost: reads append chain events too (see B8).

## Tasks API (task 4) - `app/tasks_api.py`
`POST /api/v1/organizations/{org}/tasks` (Idempotency-Key required; emits `aurora.task.created.v1`),
`GET .../tasks` (keyset cursor on id, `status` filter), `GET .../tasks/{id}`,
`POST .../tasks/{id}/start` (approved -> in_progress, `aurora.task.started.v1`),
`POST .../tasks/{id}/complete` (in_progress -> completed, `aurora.task.completed.v1`). Same transaction as the task row,
audit event and idempotency record. Errors RFC 9457. The legacy model has no approval-free start, so `start` requires the
legacy `approved` status (set by legacy `/approve`).

## Row-Level Security (task 5) - migration `0024_row_level_security`
Tables: `enterprise_audit_events`, `enterprise_audit_heads`, `enterprise_approvals`, `outbox_events`,
`idempotency_records` (`organization_id`) and `tasks` (`company_id`). Policy `tenant_isolation` (USING and WITH CHECK):
row visible/writable iff `app.current_org_id` is unset/empty OR equals the row's tenant. The /api/v1 tenant dependency
calls `set_rls_org()`, which sets `app.current_org_id` with `set_config(..., true)` (transaction-local) and a Session
`after_begin` listener re-applies it for every later transaction of that session, so commits do not drop the scope and
nothing leaks through the connection pool.
- Deliberate trade-off: unset = unrestricted, so the ~97 legacy routes, workers, the outbox relay and migrations keep
  working. RLS therefore protects /api/v1 request sessions today; legacy routes gain it when they call `set_rls_org`
  (then switch the policy to strict by a follow-up migration).
- `FORCE ROW LEVEL SECURITY` is on, so the policy also binds the table OWNER.
- REQUIRED DB ROLE SETUP to actually enforce it: the application must connect as a role that is NOT a superuser and does
  NOT have `BYPASSRLS` (superusers and BYPASSRLS roles always bypass RLS, FORCE or not). Example:
  `CREATE ROLE aurora_app LOGIN PASSWORD '<secret>' NOSUPERUSER NOBYPASSRLS;`
  `GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO aurora_app;`
  `GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO aurora_app;`
  Run Alembic with a separate owner/migration role. For the audit table additionally
  `REVOKE UPDATE, DELETE, TRUNCATE ON enterprise_audit_events FROM aurora_app;` (defence in depth next to the triggers).
- Tests: `test_pg_rls_blocks_cross_tenant_rows_for_non_owner_role` (non-superuser role: SELECT/UPDATE/INSERT across
  tenants blocked, scope survives commit, no leakage to the next session) and
  `test_pg_rls_covers_enterprise_tables_and_force_applies_to_owner` (role made table owner is still restricted; all six
  tables have RLS enabled+forced).

## Verifier findings from increment 1
| ID | Status | What was done |
|----|--------|---------------|
| B1 | FIXED | Chain lock is `FOR NO KEY UPDATE` (`with_for_update(key_share=True)`): still serialises writers, not blocked by FK `KEY SHARE`. Two-thread PostgreSQL test (`test_pg_b1_...`) inserts the approval row first (the exact deadlock path) then appends. |
| B2 | PARTIALLY FIXED | New `enterprise_audit_heads` (seq+hash per org, migration 0023, backfilled) updated under the same lock; `verify_audit_chain` compares the tail to it, so tail truncation is detected (test on SQLite and PostgreSQL) and verification streams in constant memory. Still unkeyed SHA-256 and head lives in the same database: someone who can rewrite BOTH tables or disable triggers can forge. External anchoring/HMAC remains future work. |
| B3 | FIXED (app-role REVOKE is deployment config) | Session `do_orm_execute` guard blocks `Query.delete()/update()` and Core DML on the model; statement-level `BEFORE TRUNCATE` trigger (0023); PostgreSQL test proves UPDATE, DELETE and TRUNCATE are rejected. REVOKE + non-owner role documented above. |
| B4 | FIXED | `expires_at` (default 24h, `ttl_seconds` 60s-7d), `consumed_at`, `consumed_by`; `consume_approval()` + `POST /approvals/{id}/consume` re-check status, expiry, single use, exact binding and policy version under a row lock at use time; `verify_approval()` read-only; expired pending approvals cannot be granted. Concurrent-consume PostgreSQL test: exactly one winner. NOT done: validating that `target_id`/`artifact_digest` refer to real objects. |
| B5 | FIXED (documented + relay) | See "Outbox reconciliation". Relay not yet scheduled. |
| B6 | FIXED (bounds) | Cursor must be 0..2^31-1 else 400 `invalid_cursor`. Approvals list is still OFFSET-paged (not keyset). |
| B7 | PARTIALLY FIXED | Malformed key -> 400 `idempotency_key_invalid` (missing stays 428); `purge_expired_idempotency()` TTL helper (not scheduled). Grant/reject remain non-idempotent. |
| B8 | NOT FIXED | Denied attempts and now every authz decision append chain events; no rate limiting/aggregation. Lock window is short (commit right after append). |
| B9 | FIXED | Unhandled exceptions on `/api/v1` return problem+json 500 with the correlation id and no internals; legacy routes keep the plain 500. |

## Legacy routes: authorization migration backlog
These routes in `app/api.py` still use `require_company`/`get_membership` role tuples (not `require_permission`, no chain
audit, no RLS context). Do not rewrite wholesale; migrate by domain behind /api/v1.

```
GET /api/companies/{company_id}/software-projects
POST /api/companies/{company_id}/software-projects
GET /api/companies/{company_id}/software-projects/{project_id}/tasks
POST /api/companies/{company_id}/software-projects/{project_id}/plan
POST /api/companies/{company_id}/software-projects/{project_id}/tasks
PATCH /api/companies/{company_id}/software-projects/{project_id}/tasks/{task_id}
POST /api/companies/{company_id}/software-projects/{project_id}/tasks/{task_id}/runs
GET /api/companies/{company_id}/software-projects/{project_id}/runs/{run_id}/test-result
GET /api/companies/{company_id}/software-projects/{project_id}/runs
GET /api/companies/{company_id}/software-projects/{project_id}/quality-metrics
POST /api/companies/{company_id}/software-projects/{project_id}/repair-attempts
GET /api/companies/{company_id}/software-projects/{project_id}/repair-attempts
POST /api/companies/{company_id}/software-projects/{project_id}/runs/{run_id}/repair-report
GET /api/companies/{company_id}/software-projects/{project_id}/runs/{run_id}/repair-report
GET /api/companies/{company_id}/software-projects/{project_id}/runs/{run_id}/events
POST /api/companies/{company_id}/software-projects/{project_id}/runs/{run_id}/approve
GET /metrics
GET /health
GET /health/ready
POST /api/setup/bootstrap
POST /api/auth/login
POST /api/auth/password-reset/request
POST /api/auth/password-reset/confirm
POST /api/auth/logout
GET /api/me
GET /api/companies/{company_id}/iam/permissions
GET /api/auth/sessions
DELETE /api/auth/sessions/{session_id}
POST /api/auth/mfa/setup
POST /api/auth/mfa/enable
POST /api/auth/mfa/disable
GET /api/companies/{company_id}/dashboard
POST /api/companies/{company_id}/ai-ceo/plans/preview
POST /api/companies/{company_id}/ai-ceo/plans/approve
GET /api/companies/{company_id}/ai-ceo/briefing
GET /api/companies/{company_id}/tasks
POST /api/companies/{company_id}/tasks
PATCH /api/companies/{company_id}/tasks/{task_id}
DELETE /api/companies/{company_id}/tasks/{task_id}
POST /api/companies/{company_id}/tasks/{task_id}/approve
POST /api/companies/{company_id}/tasks/{task_id}/reject
GET /api/companies/{company_id}/workflow/overview
GET /api/companies/{company_id}/workflow/overdue
POST /api/companies/{company_id}/tasks/{task_id}/start
POST /api/companies/{company_id}/tasks/{task_id}/complete
GET /api/companies/{company_id}/audit
GET /api/companies/{company_id}/departments
POST /api/companies/{company_id}/departments
GET /api/companies/{company_id}/agents
POST /api/companies/{company_id}/agents
POST /api/companies/{company_id}/ai-ceo/agents/assign-tasks
GET /api/companies/{company_id}/ai-ceo/agents/task-queue
POST /api/companies/{company_id}/ai-ceo/agents/{agent_id}/execute-assigned-tasks
GET /api/companies/{company_id}/ai-ceo/agents/executions
POST /api/companies/{company_id}/agents/{agent_id}/run
POST /api/companies/{company_id}/members
GET /api/companies/{company_id}/members
PATCH /api/companies/{company_id}/members/{user_id}
POST /api/companies/{company_id}/ownership/transfer
PATCH /api/companies/{company_id}/members/{user_id}/status
POST /api/companies/{company_id}/planning/generate
GET /api/companies/{company_id}/customers
POST /api/companies/{company_id}/customers
PATCH /api/companies/{company_id}/customers/{customer_id}
GET /api/companies/{company_id}/projects
POST /api/companies/{company_id}/projects
PATCH /api/companies/{company_id}/projects/{project_id}
GET /api/companies/{company_id}/products
POST /api/companies/{company_id}/products
PATCH /api/companies/{company_id}/products/{product_id}
GET /api/companies/{company_id}/finance
POST /api/companies/{company_id}/finance
GET /api/companies/{company_id}/knowledge
POST /api/companies/{company_id}/knowledge
GET /api/companies/{company_id}/automations
POST /api/companies/{company_id}/automations
GET /api/companies/{company_id}/tasks/{task_id}/comments
POST /api/companies/{company_id}/tasks/{task_id}/comments
GET /api/companies/{company_id}/agent-executions
GET /api/companies/{company_id}/notifications
POST /api/companies/{company_id}/notifications/{notification_id}/read
POST /api/companies/{company_id}/tasks/{task_id}/status
POST /api/companies/{company_id}/tasks/{task_id}/complete-after-review
POST /api/companies/{company_id}/tasks/execute-bulk
POST /api/companies/{company_id}/tasks/preview-internal-actions
POST /api/companies/{company_id}/tasks/run-internal-actions
POST /api/companies/{company_id}/tasks/preview-routing
POST /api/companies/{company_id}/tasks/run-internal-reports
POST /api/companies/{company_id}/tasks/export-bulk
GET /api/companies/{company_id}/tasks/execution-history
POST /api/companies/{company_id}/tasks/lifecycle-summary
POST /api/companies/{company_id}/tasks/start-bulk
POST /api/companies
DELETE /api/companies/{company_id}/members/{user_id}
DELETE /api/companies/{company_id}/customers/{customer_id}
DELETE /api/companies/{company_id}/projects/{project_id}
DELETE /api/companies/{company_id}/products/{product_id}
```

## Still unverified / not done
- RLS role enforcement was proven on the test container with a purpose-made role, not on a production deployment topology.
- Relay against a real Redis (fake client in tests). Redis/worker wiring not done.
- Hash chain remains tamper-evident, not tamper-proof (B2).
