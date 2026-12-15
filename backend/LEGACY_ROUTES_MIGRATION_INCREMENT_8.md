# Legacy routes migration - Increment 8 (batch 2: tasks family)

Inventory: `LEGACY_ROUTES_INVENTORY.md` (rows updated). Previous batch: `LEGACY_ROUTES_MIGRATION_INCREMENT_7.md`.

## Scope: 34 routes (all in `app/api.py`)
The 30 routes whose handlers use `tasks` (inventory rows 36, 38-40..49, 55-57, 59, 65, 81, 82, 86-93, 95, 96) plus four routes of the same
family that only touch the newly protected tables or the task audit trail: `ai-ceo/plans/preview` (37, no DB), `ai-ceo/agents/executions` (58),
`agent-executions` (83), `tasks/execution-history` (94). Not deleted, no path/shape change. Of the 97 application routes, 50 are now on the
IAM engine + RLS-scoped session (16 + 34); 47 remain.

## What changed (all under `backend/`)
* `app/api.py`: the 34 handlers take `ctx: TenantContext = Depends(tasks_read|tasks_create|tasks_update|tasks_approve|tasks_manage)`
  (built with `build_company_permission`, the increment-7 mechanism) instead of `current_user`/`get_db` + `require_company`; bodies are
  otherwise untouched (`user, db = ctx.user, ctx.db`). `review_task` and `transition_task` now receive `ctx` and use `ctx.role`
  instead of re-reading the membership (same value; `get_membership` call removed, one query less). `ai_ceo_execute_assigned_tasks`
  calls `run_internal_actions(company_id, body, ctx)` (same gate, same session).
* `app/iam.py`: ONE new permission `tasks.manage` = owner, admin, manager. All other mappings reuse existing permissions.
  Side effect: `/api/companies/{id}/iam/permissions` lists it for those three roles.
* `app/enterprise_core.py` (CRLF preserved): `RLS_PROTECTED_TABLES` += `task_comments`, `agent_executions`, `ai_ceo_plan_approvals`.
* `alembic/versions/0033_tasks_family_rls.py` (down_revision `0032_kill_switch_policy_split`): the 0024/0030 `tenant_isolation` policy
  (`org unset OR company_id = org`, USING + WITH CHECK) + ENABLE/FORCE RLS on the three tables; PostgreSQL only; missing tables skipped;
  downgrade drops policies and disables RLS.
* `tests/test_legacy_tasks_rls_increment8.py`; inventory rows/totals.

## Permission mapping per route (old gate = argument of `require_company`)
`tasks.read` = all five roles; `tasks.create` = `tasks.update` = owner/admin/manager/operator; `tasks.approve` = `tasks.manage` = owner/admin/manager.
Verified against `ROLE_PERMISSIONS` and by the role-matrix test (each of the 34 routes x 5 roles).

| Route | Old gate | New permission | Same set? |
|---|---|---|---|
| GET dashboard; GET ai-ceo/briefing; GET tasks; GET workflow/overview, workflow/overdue; GET ai-ceo/agents/task-queue; GET tasks/{id}/comments; GET tasks/execution-history; POST tasks/preview-internal-actions, preview-routing, export-bulk, lifecycle-summary | any member | `tasks.read` | yes |
| POST ai-ceo/plans/preview; POST tasks | owner,admin,manager,operator | `tasks.create` | yes |
| PATCH tasks/{id}; POST tasks/{id}/start, complete, status, complete-after-review, comments; POST tasks/start-bulk, execute-bulk, run-internal-actions, run-internal-reports; POST ai-ceo/agents/assign-tasks, {agent}/execute-assigned-tasks; GET ai-ceo/agents/executions; POST agents/{id}/run | owner,admin,manager,operator | `tasks.update` | yes |
| POST ai-ceo/plans/approve; POST tasks/{id}/approve, reject | owner,admin,manager | `tasks.approve` | yes |
| DELETE tasks/{id}; POST planning/generate; GET agent-executions | owner,admin,manager | `tasks.manage` (NEW) | yes (the existing `tasks.delete` is owner/admin only: using it would have removed manager's access; `agents.manage` is owner/admin only) |

Notes: `tasks.update` guards some routes that are not literally "updates" (agent execution history, agent run) only because their legacy set is
exactly that set; no existing permission with a closer name matches. Role-dependent logic inside the handlers (self-approval rule,
operator may advance only own/unassigned tasks) is unchanged and now reads the role from `ctx`.

## Tables newly protected (0033) and sharing analysis
`task_comments`, `agent_executions`, `ai_ceo_plan_approvals` (all `company_id`). `tasks` already had RLS (0024). Findings:
* Only legacy `app/api.py` handlers read/write these three tables (grep over app, worker, scripts, observability, ha, SQL). `/api/v1` agent
  executions use `kernel_agent_executions` (0025), a different table. `metrics.py` gauges, the outbox relay, workers, integrity jobs and
  backups do not touch them. The in-process overdue-notification sweep reads `tasks`/`memberships`/`notifications` unscoped (unchanged; unset org = unrestricted).
* The policy still treats an unset org as unrestricted (not changed globally), so any unscoped reader/writer keeps working.
* FK `task_comments.task_id -> tasks ON DELETE CASCADE` (and `companies` cascades) run as RI actions, which bypass RLS; the PostgreSQL role test deletes a task with a comment through the route and
  confirms the cascade.
* Other tables the family touches (`audit_logs`, `customers`, `projects`, `products`, `finance_entries`, `agents`, `automation_rules`, `notifications`, `memberships`) still have no RLS (next batches); the routes only set the org setting for them.

## Compatibility notes
* Paths, request/response bodies, status codes and Arabic `detail` strings unchanged (403/404 for membership/permission failures keep the
  legacy text; handler-raised 403/404/409/422/503 untouched; `export-bulk` still returns the ZIP stream).
* Intended behavioural differences, same as increment 7: (1) every denial and every non-GET request (including POST "preview"/"read" routes
  such as `preview-routing` or `lifecycle-summary`, which are POST) appends an `authz.allow`/`authz.deny` event to the tenant hash-chained
  `enterprise_audit_events` and commits (one extra commit per such request; legacy `audit_logs` rows are written exactly as before). Expect
  more chain growth from polling-style POST previews. (2) Membership/permission failures are raised before request-body/query validation,
  so a non-member/unauthorised caller sending an invalid body gets 404/403 instead of 422. (3) `tasks.manage` appears in `/iam/permissions`.
* `handler -> handler` call `run_internal_actions` now takes the context; no other caller exists (grep). Existing tests call these routes over HTTP only.
* `/api/v1` task routes are untouched. Frontend not edited.

## Tests (`tests/test_legacy_tasks_rls_increment8.py`)
(a) full authorised flow with shapes/status codes across all families (CRUD, review incl. self-approval 403, workflow, status, comments,
complete-after-review, bulk/preview/report/export/lifecycle/history, execute-bulk 503 w/o provider, dashboard/briefing/workflow, plan preview/approve/replay/409,
planning/generate, assign/queue/execute-assigned (idempotent replay)/histories/legacy agent run); (b) role matrix: 34 routes x 5 roles,
403 + legacy body exactly where the old gate denied, never 403 where it allowed, denials chained as `authz.deny`, nothing mutated by a denied call;
IAM permission set test; (c) cross-tenant: 404 with legacy body on all 34 routes, B's company id with A's ids -> 404/zero rows, lists/queue/histories/comments empty, plan request id not shared, A untouched, no authz event in the probed org;
(d) PostgreSQL as NOSUPERUSER NOBYPASSRLS role: startup check passes (incl. new tables, `enforce_rls_role(..., "production")`), full seeded flow for both tenants,
`app.current_org_id` set per request, cascade delete, and with the app filter "forgotten" a session scoped to A sees 0 rows of B in
`tasks` and the three new tables, cross-tenant UPDATE/DELETE affect 0 rows, cross-tenant INSERT into each new table is rejected by the policy, own-tenant UPDATE works,
unscoped session unrestricted (documented limit); migration 0033 policies present, forced, same predicate as 0024.

## Test commands and exact results (this machine, PostgreSQL 16 at localhost:55432, run from `backend/`)
* SQLite only (`TEST_DATABASE_URL` unset): `pytest -p no:cacheprovider tests/test_legacy_tasks_rls_increment8.py` -> **4 passed, 7 skipped** (PG-only), 92.19 s.
* PostgreSQL: `pytest -p no:cacheprovider tests/test_legacy_tasks_rls_increment8.py -rs` -> **9 passed, 2 skipped** (the SQLite-parametrised variants of the two PG-only tests), 341.67 s.
* PostgreSQL: `pytest -p no:cacheprovider tests/test_migration_chain.py -rs` -> **4 passed**, 70.78 s (single head, parents resolve, unique ids, fresh upgrade/downgrade round trip through 0033).
* SQLite, existing tests touching the changed code (`TEST_DATABASE_URL` unset): `pytest -p no:cacheprovider tests/test_authz_integration.py tests/test_increment4_findings.py tests/test_legacy_software_rls_increment7.py tests/test_enterprise_core.py tests/test_persistence_increment4.py tests/test_planning.py tests/test_internal_action_directives.py tests/test_task_action_directive_separation.py tests/test_iam_policy.py tests/test_tenant_query_indexes.py` -> **66 passed, 79 skipped** (PostgreSQL variants), 233.52 s.
Not run: the PostgreSQL variants of the existing files above and the rest of the suite (per instructions), notably `test_increment5_operations.py`, `test_review_4_6_backend.py`, `test_kernel_integration.py`.

## Remaining batches (priority order)
1. Finance + CRM (`finance_entries`, `customers`, `projects`, `products`): existing `finance.*`/`crm.*` permissions match some gates but not delete (operator has `crm.write`) - add delete permissions; RLS on the four tables.
2. Members/ownership/status (security-critical; global effects of `change_member_status`, token-version bumps; `add_member` discloses e-mail membership) - design first.
3. Knowledge, automations, departments, agents list/create, notifications, legacy `audit` read: IAM + RLS on `knowledge_documents`, `automation_rules`, `departments`, `agents`, `notifications`, `audit_logs`.
4. Auth/system routes (no tenant scope): `/metrics`, `/docs` exposure, `POST /api/companies` limits.
5. Remove the legacy ungoverned `agents/{id}/run` once callers use `/api/v1/.../agent-executions`.
6. Strict policy (unset org = no rows) with the explicit `app.rls_system` context for workers (V6-07 staged plan); the overdue sweep, backups and migrations need that context first.
