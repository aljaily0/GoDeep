# Legacy routes migration - Increment 7 (batch 1: software factory)

Inventory of all 97 legacy application routes: `LEGACY_ROUTES_INVENTORY.md`.

## Finding that changes the premise
The 0024 policy is `app.current_org_id IS UNSET OR company_id = setting`. A legacy route that never sets the org therefore sees
ALL rows under the NOBYPASSRLS app role - it does not see zero rows and does not break. By code reading, none of the legacy routes
fails for lack of privileges, and none leaks across tenants through the API (every query is filtered by the path `company_id`
after a membership check). The real gap is defence in depth: legacy routes have no RLS context, and only `tasks` (of the legacy
business tables) has a policy. (Un-migrated routes were not executed under the role; this is reasoning, not a test.)

## Batch chosen: software factory (16 routes, `/api/companies/{id}/software-projects/...`)
Why this batch: coherent family with its own six tables, none with RLS; it authorises code-execution requests (run approval) and
reads worker artifacts, so a tenant-isolation slip is the most consequential; no existing test calls its handlers directly (no
signature coupling); the worker/repair persistence code uses unscoped sessions and stays unaffected (unset = unrestricted).
Weighed and deferred: the `tasks`-family (30 routes; the table already has RLS but the family is large and shared with `/api/v1`, and
direct-call tests exist for helpers) and members/ownership (security-critical, needs its own design).

## What changed (all under `backend/`)
* `app/iam.py`: new permissions `software.read` (all five roles) and `software.write` (owner, admin, manager). New permissions were
  needed because `projects.write` also contains `operator`, which would have widened access (the old gate was owner/admin/manager).
  Side effect: `/api/companies/{id}/iam/permissions` now lists these two entries.
* `app/enterprise_core.py`: `build_company_permission(current_user, not_found_detail=, denied_detail=)` - same engine as
  `build_tenant_dependencies` (membership -> 404, `authorize`, `authz.allow` for writes / `authz.deny` for denials chained and committed,
  `set_rls_org`) but bound to the legacy `company_id` path parameter and returning the legacy Arabic `detail` strings. `resolve_tenant`
  gained an optional `not_found_detail`. `RLS_PROTECTED_TABLES` now includes the six software tables (production startup check).
* `app/api.py`: the 16 handlers take `ctx: TenantContext = Depends(software_read|software_write)` instead of `current_user`/`get_db` +
  `get_membership`/`require_company`; bodies are otherwise untouched (`user, db = ctx.user, ctx.db`). Paths, models, status codes untouched.
* `alembic/versions/0030_software_factory_rls.py`: `tenant_isolation` policy + ENABLE/FORCE RLS on `software_projects`, `software_tasks`,
  `software_task_runs`, `software_task_run_events`, `software_repair_attempts`, `software_repair_cycle_reports` (0024 pattern, PostgreSQL only,
  missing tables skipped, reversible: downgrade drops policies and disables RLS).
* `tests/test_legacy_software_rls_increment7.py`.

## Compatibility notes
* Same paths, request/response bodies, status codes. 403/404 bodies are still `{"detail": "<same Arabic text>"}` (non-`/api/v1` paths keep the
  default error handler).
* Behavioural differences (intended): (1) each denial and each successful write now also appends an `authz.deny`/`authz.allow` event to the
  tenant's hash-chained `enterprise_audit_events` (reads are not chained) - extra audit rows and one extra commit per write request;
  the legacy `audit_logs` rows are still written exactly as before. (2) Membership/permission failures are now raised before request-body
  validation, so a non-member/unauthorised caller sending an invalid body gets 404/403 instead of 422. (3) the two new IAM permissions
  appear in `/iam/permissions`.
* The software worker, repair persistence and migrations run without an org setting and are unrestricted (0024 convention).
* Frontend `frontend/app/software-factory/page.tsx` uses these paths unchanged (not edited, not run).

## Tests
`tests/test_legacy_software_rls_increment7.py` (SQLite + PostgreSQL via the `env` fixture; role test PostgreSQL only):
(a) full authorised flow for owner/admin/manager with shapes, idempotent run replay, approval, events, repair attempt/report, viewer/operator reads;
(b) viewer and operator get 403 on all 8 write routes (legacy body), nothing written, `authz.deny` chained;
(c) cross-tenant: 404 with legacy body on all 16 probes, B's company id with A's ids 404, lists show only own rows, no authz event written into the probed org;
(d) PostgreSQL as NOSUPERUSER NOBYPASSRLS role: startup RLS check passes (incl. new tables), routes work for both tenants, the request sessions set
`app.current_org_id` (captured `set_config` calls), and with the app filter "forgotten" a session scoped to A sees 0 rows of B in all six tables,
cross-tenant UPDATE/DELETE affect 0 rows, INSERT into B is rejected by the policy, unscoped session is unrestricted (documented limit); migration
policies present and forced. Plus an IAM-matrix test.

Exact results (this machine, PostgreSQL 16 at localhost:55432):
* SQLite only (`TEST_DATABASE_URL` unset): `pytest -p no:cacheprovider tests/test_legacy_software_rls_increment7.py` -> 4 passed, 7 skipped (PG-dependent).
* With PostgreSQL: `pytest -p no:cacheprovider tests/test_legacy_software_rls_increment7.py tests/test_migration_chain.py -k "postgres or pg_ or fresh_postgresql or head or unique or parents or ancestry or sequence"` -> 8 passed, 2 skipped (the SQLite-parametrised variants of the two PG-only tests), 5 deselected, 271.92 s. This includes the fresh PostgreSQL upgrade/downgrade round trip through 0030.
* Existing tests, SQLite (`tests/test_iam_policy.py test_software_factory_schema.py test_enterprise_core.py test_health.py test_tenant_query_indexes.py`): 29 passed, 18 skipped, 1 failed. The failure is `test_health` readiness, which needs a live database at the default `localhost:5432` (`password authentication failed for user "aurora"`) - environmental, unrelated to this change (not re-run on the original code to confirm).
Not run: the rest of the suite (per instructions), notably `test_persistence_increment4.py`, `test_increment5_operations.py`, `test_authz_integration.py` and the PostgreSQL variants of `test_enterprise_core.py`, which exercise `RLS_PROTECTED_TABLES`/`build_tenant_dependencies`/`resolve_tenant` that were touched (the change to them is additive).

## Remaining batches (priority order)
1. Tasks family (30 routes: CRUD, workflow, bulk/internal actions/reports, comments, AI-CEO plan/agent routes, planning, agent run): `tasks` already has RLS; wire `set_rls_org` + IAM (`tasks.*`, some need new perms because operator/viewer gates differ), add RLS for `task_comments`, `agent_executions`, `ai_ceo_plan_approvals`; remove the legacy agent run once callers move to `/api/v1`.
2. Finance + CRM (`finance_entries`, `customers`, `projects`, `products`): existing `finance.*`/`crm.*` permissions match some gates but not delete (operator has `crm.write`) - add delete permissions; RLS on the four tables.
3. Members/ownership/status (security-critical): design the global effects first (`change_member_status` and token-version bumps are cross-tenant by design; `add_member` attaches existing users and discloses e-mail membership).
4. Knowledge, automations, departments, agents, notifications, dashboard/briefing, legacy audit read: IAM + RLS on `knowledge_documents`, `automation_rules`, `departments`, `agents`, `notifications`, `audit_logs`.
5. Auth/system routes: no tenant scope; decide `/metrics` and `/docs` exposure, and `POST /api/companies` limits.
6. Finally flip the policy to strict (unset = no rows) with explicit system-context for workers, once every route sets the org.
