# Legacy routes migration - Increment 10a + 10b (members family + RLS on `memberships`)

Design (authoritative for scope): `LEGACY_MEMBERS_DESIGN_INCREMENT_10.md` (now with a "Decisions (user, 2026-12-16)" section). Inventory: `LEGACY_ROUTES_INVENTORY.md` (rows 60-64 and 98 updated, all `File:line` values refreshed). Previous batches: `_7`, `_8`, `_9`.

## Scope
* **10a - mechanical migration, no behavioural change** beyond the standard increment 7-9 differences: 6 routes (all in `app/api.py`): add member, list members, change role, transfer ownership, change member status, remove member.
* **10b - RLS on `memberships`** (migration 0035, same loose predicate as 0034).
* Of the 97 application routes, **70 are now on the IAM engine + RLS-scoped session (16 + 34 + 14 + 6); 27 remain** (11 tenant business routes: knowledge, automations, departments, agents list/create, notifications, audit; 16 user/auth/system routes).
* NOT in this increment (user decisions Q1, Q2, Q4): invitations (10e), per-organization suspension (10d), DB-enforced single owner (10c). Remaining design questions Q3, Q5-Q12 are still open.

## What changed (all under `backend/`)
* `app/api.py`: the 6 handlers take `ctx: TenantContext = Depends(members_read|members_manage|members_suspend|ownership_transfer)` (built with `build_company_permission`) instead of `current_user`/`get_db` + `require_company`; bodies otherwise untouched (`user, db = ctx.user, ctx.db`). In `transfer_company_ownership` the actor membership is loaded with `get_membership` (same identity-mapped object the dependency loaded, so the legacy stale-read behaviour is exactly preserved).
* `app/iam.py`: NEW owner-only permissions `members.suspend` and `company.transfer_ownership` (`members.manage_admin` already existed, owner only, previously unused). They appear in `/api/companies/{id}/iam/permissions` for the owner. Frontend mirror (`frontend/app/enterprise/_lib/permissions.ts`) NOT edited (open question Q11).
* `app/enterprise_core.py` (CRLF preserved): new `TenantContext.require_audited(permission, detail, details=None)` (handler-internal check: a denial is chained as `authz.deny` with `scope: "handler"`, committed, then raised as 403 with the legacy Arabic detail); `RLS_PROTECTED_TABLES` += `memberships` (production startup check covers it).
* `alembic/versions/0035_memberships_rls.py` (down_revision `0034_finance_crm_rls`): `ENABLE` + `FORCE` RLS and the `tenant_isolation` policy (`org unset OR company_id = org`, USING + WITH CHECK) on `memberships`; PostgreSQL only; downgrade drops policy and disables RLS. No schema change.
* `tests/test_legacy_members_rls_increment10.py`; inventory; design doc decisions section.

## Permission mapping per route
| Route | Old gate | New permission | Same set? |
|---|---|---|---|
| GET members | owner,admin,manager | `members.read` | yes |
| POST members | owner,admin; role=admin only if actor is owner | `members.manage`; handler: `ctx.require_audited("members.manage_admin", ...)` when `body.role == "admin"` | yes |
| PATCH members/{id} (role) | owner,admin; admin-touching (target role or new role = admin) only for owner | `members.manage`; handler `members.manage_admin` when target role or new role is admin | yes |
| DELETE members/{id} | owner,admin; admin target only for owner | `members.manage`; handler `members.manage_admin` when target is admin | yes |
| PATCH members/{id}/status | owner | `members.suspend` (NEW, owner only) | yes |
| POST ownership/transfer | owner | `company.transfer_ownership` (NEW, owner only) | yes |

Handler-internal checks: `actor.role != "owner"` (actor is already owner or admin there) is exactly "does not hold `members.manage_admin`" (owner only), so mapping it to the permission changes no outcome. Each check sits at the same position in the handler as before (after the self / not-found / owner-target checks), keeps the same Arabic `detail` and status 403, and is evaluated only in the same conditions. The other handler checks (self change/removal/disable, target is owner, 404s, company-name confirmation, 400s) are not permissions and are unchanged.

## Behavioural differences (all expected; documented)
1. Standard increment 7-9 differences: every denial and every non-GET request appends `authz.allow`/`authz.deny` to the tenant hash chain and commits (one extra commit); permission/membership failures are raised before body validation (a non-member or unauthorised caller with an invalid body gets 404/403 instead of 422); new permissions appear in `/iam/permissions`.
2. Handler-level admin/owner denials (403 on admin granting/altering/removing admin) now ALSO append an `authz.deny` chained event (additive; response unchanged). Before the handler check, the dependency has already chained an `authz.allow` for the request (it is a non-GET), so such a request leaves `authz.allow` then `authz.deny`.
3. Nothing else: status codes, bodies, Arabic strings, role sets, `users.is_active` / `token_version` effects and legacy `audit_logs` rows are identical (tests).

## RLS on `memberships` (10b): reader/writer analysis (own repo-wide grep, re-verified)
Grep for `Membership|memberships` over `backend/` (app, worker*, distributed_worker, scripts, ha, observability, metrics.py, backup_*, integrity_jobs, outbox_relay, audit_seal, alembic) and the repository outside `frontend/`/`aurora/`: only `app/api.py`, `app/enterprise_core.py`, `app/tasks_api.py` and `app/models.py` use the table; `ha/dr-drill` snapshots and backups count/copy tables generically with an unset org (unrestricted under the loose policy). Findings per reader:
| Reader/writer | Org set when it runs? | Effect of 0035 |
|---|---|---|
| `resolve_tenant` / `get_membership` / `require_company` lookups | filter (company, user); `set_rls_org` comes after the lookup in `resolve_tenant` | none |
| tenant routes' assignee / admin / member-count queries (api.py ~1219-1263, 1803; tasks_api.py:64) | org set = same company they already filter by | none (own org only) |
| the 6 member handlers | org = path company | own rows only (intended) |
| `GET /api/me` | **unset** (user-scoped, not a tenant dependency) | unrestricted: a multi-company user still sees all companies (tested on PG under the app role) |
| `audit_user_security_event` (reset, logout, revoke, MFA enable/disable) | **unset** (these routes never call `set_rls_org`) | unrestricted: audit rows still reach every org of the user (tested for logout under the role) |
| overdue-notification sweep (own `SessionLocal`, non-production only) | **unset** | unrestricted |
| bootstrap, `create_company` inserts | **unset** | INSERT allowed (unset org) |
| login, `current_user` | do not read `memberships` | none |
| FK cascades, DR drill, backups, migrations | unset / bypass | none |

**Cross-org reads or writes of `memberships` while an org is set in the same transaction: NONE found.** No migrated route calls `audit_user_security_event` or queries a user's memberships across companies after `set_rls_org`; the only user-scoped readers (`/api/me`, `audit_user_security_event`) are on routes that never set the org. `change_member_status` and `transfer_company_ownership` touch `users` (no RLS) and only the current company's `memberships`. Hence no behaviour had to be changed and there is no blocker. Caveat for the later increments: the design's 10d/5.3 fan-out (affected-orgs lookup and appending to other orgs' chains while a request org is set) WOULD hit this and needs the unscoped step the design describes.
Limit (documented, unchanged from 0024): the policy is loose, so an unscoped session is unrestricted; a strict policy (unset = no rows) is a later increment that needs the `app.rls_system` / `app.current_user_id` contexts for `/api/me`, the user-security audit, the sweep, bootstrap and `create_company`.

## Threats from the design that remain OPEN (not fixed here) and the increment that fixes them
* X1 shared-identity takeover, X2 forced membership without consent, U1 e-mail existence oracle (409 and hashing timing), misleading "hand over credentials" message, R1 `IntegrityError` -> 500 on concurrent add (BC-1, BC-6): **10e** (invitations; the 500 -> 409 part in 10c).
* X4 global account disable/enable by a tenant owner via `users.is_active`, X3 global logout on transfer, R5 owner disabled by race (BC-2, BC-8): **10d** (per-org suspension) / **10c** (session revocation consistency).
* R2 lost update of change_role vs transfer, R3 double ownership, R6 remove vs transfer, no DB "exactly one owner" (BC-4, BC-5): **10c**.
* U2/U3 user-id oracles in transfer and status (BC-3): **10c**.
* Audit gaps (no previous role, no chained member events beyond `authz.*`, no fan-out) (BC-9): 10c/10d.
* Ownership-transfer step-up (BC-7, Q9) and Q3, Q5-Q12: open, undecided.
* Incidental: `GET /api/auth/sessions` reads `last_seen_at` (column is `last_authenticated_at`) -> 500 (Q12): fixed separately in commit c49a11b (response key unchanged).
* Not in the DB yet: `users`, `auth_sessions`, `revoked_tokens` stay without tenant RLS by design.

## Tests (`tests/test_legacy_members_rls_increment10.py`)
(a) authorised flows with shapes/status codes for all 6 routes (409 / 422 / 404 legacy bodies, existing-user attach still unconsented, status global effect: `is_active` flip plus `token_version` bump, idempotent second call without bump, transfer happy path with both token bumps and old tokens answering 401, all transfer 400/404 variants);
(b) role matrix 6 routes x 5 roles: 403 + legacy body exactly where the old gate denied, never where allowed, `authz.deny` count equals the number of denied calls, state snapshot (memberships, `is_active`, `token_version`) identical after denials; handler-internal checks (admin granting/altering/removing admin, owner target, self, unknown ids) with exact Arabic details and chained handler-level denials; IAM permission set test and `/iam/permissions` listing;
(c) cross-tenant: 404 with the legacy body on all 6 routes, no authz events in the probed org, A's ids in B's company give the legacy per-route messages, lists contain only own rows;
(d) PostgreSQL as NOSUPERUSER NOBYPASSRLS role: startup check incl. `memberships` (`enforce_rls_role(..., "production")`), all 6 routes for both tenants, org setting per request, login and `/api/me` (multi-company user sees both companies), logout audit fan-out into both orgs, with the app filter "forgotten" a session scoped to A sees 0 memberships of B, cross-tenant UPDATE/DELETE affect 0 rows, cross-tenant INSERT rejected, unscoped session unrestricted; migration 0035 policy present, forced, same predicate.
Quantity-style coverage (global rule) is not applicable (no quantity fields); member counts 1-2-many are covered by owner-only/ sole-owner flows and 5-7 member lists.
Note for test authors: fixture companies are named `A`/`B` (1 char) but the transfer confirmation needs >= 2 chars; the tests rename them (`rename()` helper). EmailStr rejects `.local`, so API-added users use `@example.com`.

## Test commands and exact results
(run from `backend/`; PostgreSQL 16 at localhost:55432, credentials from the session env script, never written here)
* SQLite (`TEST_DATABASE_URL` unset): `..\.venv\Scripts\python -m pytest -p no:cacheprovider tests/test_legacy_members_rls_increment10.py` -> **7 passed, 10 skipped** (PG-only), ~50 s.
* PostgreSQL: same file -> **15 passed, 2 skipped** (the SQLite-parametrised variants of the two PG-only tests), 366.50 s.
* PostgreSQL: `pytest -p no:cacheprovider tests/test_migration_chain.py tests/test_authz_integration.py -rs` -> **28 passed**, 700.64 s (single head through 0035, fresh upgrade/downgrade round trip; authz integration covers the members, status and token-invalidation flows).
* SQLite: `pytest -p no:cacheprovider tests/test_iam_policy.py tests/test_legacy_finance_crm_rls_increment9.py tests/test_enterprise_core.py tests/test_review_4_6_backend.py` -> **62 passed, 46 skipped** (PostgreSQL variants), 172.62 s.
Not run (per instructions): the rest of the suite and the PG variants of the SQLite-run files. The only existing test files referencing the members/ownership routes are `test_authz_integration.py` (run on PG) and the new file; none references bootstrap or `/api/me` outside the new file.

## Remaining
10c (race/ownership hardening), 10d (per-org status), 10e (invitations), later strict RLS; batches 2-5 of increment 9's "Remaining batches" (knowledge/automations/departments/agents/notifications/audit, auth/system routes, agent run removal, strict policy).
