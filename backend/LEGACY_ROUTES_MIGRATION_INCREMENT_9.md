# Legacy routes migration - Increment 9 (batch 3: Finance + CRM)

Inventory: `LEGACY_ROUTES_INVENTORY.md` (rows updated, `File:line` values shifted by +14). Previous batches: `LEGACY_ROUTES_MIGRATION_INCREMENT_7.md`, `LEGACY_ROUTES_MIGRATION_INCREMENT_8.md`.

## Scope: 14 routes (all in `app/api.py`)
customers (list, create, patch, delete), projects (list, create, patch, delete), products (list, create, patch, delete), finance entries (list, create).
There is no finance update/delete route and no separate finance/CRM report or summary route: the finance totals are part of `GET .../finance`, and the
dashboard / AI-CEO briefing / internal reports that read these tables were already migrated in increment 8. Not deleted, no path/shape change.
Of the 97 application routes, 64 are now on the IAM engine + RLS-scoped session (16 + 34 + 14); 33 remain.

## What changed (all under `backend/`)
* `app/api.py`: the 14 handlers take `ctx: TenantContext = Depends(crm_read|crm_write|crm_delete|projects_read|projects_write|projects_delete|products_read|products_write|products_delete|finance_read|finance_write)`
  (built with `build_company_permission`, the increment-7 mechanism) instead of `current_user`/`get_db` + `require_company`; bodies otherwise untouched (`user, db = ctx.user, ctx.db`).
* `app/iam.py`: NEW permissions `crm.delete`, `projects.delete`, `products.read`, `products.write`, `products.delete`. Existing `crm.read|write`, `projects.read|write`, `finance.read|write` unchanged.
  Side effect: `/api/companies/{id}/iam/permissions` lists the new permissions for the roles that hold them.
* `app/enterprise_core.py` (CRLF preserved): `RLS_PROTECTED_TABLES` += `customers`, `projects`, `products`, `finance_entries` (production startup check covers them).
* `alembic/versions/0034_finance_crm_rls.py` (down_revision `0033_tasks_family_rls`): the 0024/0030/0033 `tenant_isolation` policy (`org unset OR company_id = org`, USING + WITH CHECK) + ENABLE/FORCE RLS
  on the four tables; PostgreSQL only; missing tables skipped; downgrade drops policies and disables RLS. All four tables have a direct `company_id` column (FK companies ON DELETE CASCADE): no schema change needed.
* `tests/test_legacy_finance_crm_rls_increment9.py`; inventory rows/totals.

## Permission mapping per route (old gate = argument of `require_company`)
| Route | Old gate | New permission | Same set? |
|---|---|---|---|
| GET customers | any member | `crm.read` (all five roles) | yes |
| POST, PATCH customers | owner,admin,manager,operator | `crm.write` | yes |
| DELETE customers | owner,admin,manager | `crm.delete` (NEW: owner,admin,manager) | yes (see below) |
| GET projects | any member | `projects.read` | yes |
| POST, PATCH projects | owner,admin,manager | `projects.write` | yes |
| DELETE projects | owner,admin,manager | `projects.delete` (NEW: owner,admin,manager) | yes |
| GET products | any member | `products.read` (NEW: all five roles) | yes |
| POST, PATCH products | owner,admin,manager | `products.write` (NEW: owner,admin,manager) | yes |
| DELETE products | owner,admin,manager | `products.delete` (NEW: owner,admin,manager) | yes |
| GET finance | owner,admin,manager | `finance.read` | yes |
| POST finance | owner,admin | `finance.write` | yes |

Delete: the legacy gate for all three delete routes is owner/admin/manager, so it never allowed operator (who holds `crm.write`). The new delete permissions are exactly that set:
**no behavioural difference and nothing widened or narrowed**; the permissions exist so that delete does not ride on `*.write` (reusing `crm.write` would have newly allowed operator to delete customers).
`products.*` is new because no product permission existed. `finance.delete` was not added: there is no finance delete route. Verified against `ROLE_PERMISSIONS` and by the role-matrix test (14 routes x 5 roles).

## Tables newly protected (0034) and sharing analysis
`customers`, `projects`, `products`, `finance_entries`. Grep over app, worker, scripts, observability, ha, SQL/migrations, metrics.py, outbox, integrity jobs, backups, docker-compose files found:
* Readers/writers: only legacy `app/api.py` handlers: the 14 routes above, plus (already on the engine since increment 8, same org context) the dashboard, AI-CEO briefing, `preview-internal-actions`,
  `run-internal-actions` (creates customers/projects/products from directives) and `run-internal-reports`. `app/models.py` defines them; migrations 0002/0011/0012 only create tables/indexes.
  `software_worker.py` only touches `software_*` tables. `metrics.py` gauges, the outbox relay, `integrity_jobs.py`, `worker.py`/`distributed_worker.py`, `backup_database.py`/`scheduled_backup.py` and `scripts/` do not reference these tables by name.
* The HA DR drill (`ha/dr-drill/drill_data.py`, `restore_drill.sh`) and backups copy/count tables generically (`pg_dump`/snapshot of table counts) with an unset org: the policy treats an unset org as unrestricted (not changed globally), so they keep working. Note `FORCE` also applies to the table owner, but with the setting unset it does not restrict.
* Foreign keys: no table references `customers`, `projects`, `products` or `finance_entries` (models + migrations checked). Outbound FKs only: `company_id -> companies ON DELETE CASCADE`, `projects.owner_user_id -> users`, `finance_entries.created_by -> users`; FK/cascade RI actions bypass RLS.
* Other tables the routes touch (`audit_logs`, `memberships`, ...) still have no RLS (next batches); the routes only set the org setting for them.

## Compatibility notes
* Paths, request/response bodies, status codes and Arabic `detail` strings unchanged (403/404 for membership/permission failures keep the legacy text; handler-raised 404/422 untouched; per-route 404s such as `العميل غير موجود` unchanged).
* Intended behavioural differences, same as increments 7/8: (1) every denial and every non-GET request (create/patch/delete) appends an `authz.allow`/`authz.deny` event to the tenant hash-chained `enterprise_audit_events` and commits (one extra commit per such request; legacy `audit_logs` rows are written exactly as before). (2) Membership/permission failures are raised before request-body/query validation, so a non-member/unauthorised caller sending an invalid body or query gets 404/403 instead of 422. (3) New permissions appear in `/iam/permissions`.
* Roles that were denied the legacy gate are still denied; roles that were allowed are still allowed (role-matrix test). Frontend not edited.

## Tests (`tests/test_legacy_finance_crm_rls_increment9.py`)
(a) full authorised flow with shapes/status codes (all four resources: create/list/filter/search/patch/delete, 422 and 404 legacy bodies, finance totals and `totals_by_currency`, currency normalisation, audit rows);
(b) role matrix: 14 routes x 5 roles, 403 + legacy body exactly where the old gate denied, never 403 where it allowed, denials chained as `authz.deny` (count equals number of denied calls), nothing mutated by a denied call (snapshot of all four lists identical); IAM permission-set test (delete = owner/admin/manager, operator cannot delete, no `finance.delete`);
(c) cross-tenant: 404 with legacy body on all 14 routes, B's company with A's ids -> entity-specific 404 (patch/delete), lists/totals contain only own rows, A untouched, no authz event in the probed org;
(d) PostgreSQL as NOSUPERUSER NOBYPASSRLS role: startup check passes (incl. the four tables, `enforce_rls_role(..., "production")`), full seeded flow incl. patch and delete for both tenants, `app.current_org_id` set per request, and with the app filter "forgotten" a session scoped to A sees 0 rows of B in all four tables, cross-tenant UPDATE/DELETE affect 0 rows, cross-tenant INSERT is rejected by the policy, own-tenant UPDATE works, unscoped session unrestricted (documented limit); migration 0034 policies present, forced, same predicate as 0024.
Quantity-style coverage (global rule) is not applicable: no quantity fields are involved; finance totals are covered with mixed income/expense.

## Test commands and exact results (this machine, PostgreSQL 16 at localhost:55432, run from `backend/`)
* SQLite only (`TEST_DATABASE_URL` unset): `pytest -p no:cacheprovider tests/test_legacy_finance_crm_rls_increment9.py` -> **4 passed, 7 skipped** (PG-only), 75.58 s.
* PostgreSQL: `pytest -p no:cacheprovider tests/test_legacy_finance_crm_rls_increment9.py -rs` -> **9 passed, 2 skipped** (the SQLite-parametrised variants of the two PG-only tests), 353.69 s.
* PostgreSQL: `pytest -p no:cacheprovider tests/test_migration_chain.py -rs` -> **4 passed**, 60.30 s (single head, parents resolve, unique ids, fresh upgrade/downgrade round trip through 0034).
* SQLite, existing tests touching the changed code (`TEST_DATABASE_URL` unset): `pytest -p no:cacheprovider tests/test_authz_integration.py tests/test_iam_policy.py tests/test_legacy_software_rls_increment7.py tests/test_legacy_tasks_rls_increment8.py tests/test_business_models.py tests/test_tenant_query_indexes.py tests/test_enterprise_core.py tests/test_internal_action_directives.py` -> **39 passed, 55 skipped** (PostgreSQL variants), 181.80 s.
Not run: the PostgreSQL variants of the existing files above and the rest of the suite (per instructions). There is no existing finance/CRM-specific test file; those routes are exercised in `test_authz_integration.py` (passed).

## Remaining batches (priority order)
1. Members/ownership/status (security-critical; global effects of `change_member_status`, token-version bumps; `add_member` discloses e-mail membership) - design first.
2. Knowledge, automations, departments, agents list/create, notifications, legacy `audit` read: IAM + RLS on `knowledge_documents`, `automation_rules`, `departments`, `agents`, `notifications`, `audit_logs`.
3. Auth/system routes (no tenant scope): `/metrics`, `/docs` exposure, `POST /api/companies` limits.
4. Remove the legacy ungoverned `agents/{id}/run` once callers use `/api/v1/.../agent-executions`.
5. Strict policy (unset org = no rows) with the explicit `app.rls_system` context for workers (V6-07 staged plan); the overdue sweep, backups, the DR drill and migrations need that context first.
