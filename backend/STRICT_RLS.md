# Strict (fail-closed) Row-Level Security - migration 0041

## Problem

Migrations 0024..0039 created one `tenant_isolation` policy per tenant table of the form
`current_setting('app.current_org_id') IS NULL OR <tenant column> = <org>`. A request handler that forgot
`set_rls_org` (or a new background job) therefore silently saw and could write EVERY tenant. The database only
protected code that had already remembered to scope itself.

## Design

Policies are now strict. For every table in `RLS_PROTECTED_TABLES`:

```
USING / WITH CHECK ( app.rls_system = 'on'  OR  <tenant column> = NULLIF(app.current_org_id,'')::integer )
```

With the org setting unset the comparison is NULL: **no rows are visible and every INSERT/UPDATE is rejected** (the
role stays NOSUPERUSER NOBYPASSRLS; FORCE RLS is unchanged).

Special tables:

| Table | Policy |
|---|---|
| `kernel_kill_switches` | SELECT: `scope='global'` (readable by every session, incl. unscoped) OR system OR own `tenant_id`. INSERT/UPDATE/DELETE: system OR (`scope='tenant'` AND own tenant). A tenant session can neither delete nor rewrite the global row. |
| `kernel_tenant_allowlists` | was already strict (0032); gains only the system flag. |
| `memberships` | org match OR system OR `user_id = app.current_user_id` (see "user scope"). |

### Bypass mechanism: option (b), transaction-local flag, one module

`app/rls_system.py` is the only code that sets `app.rls_system` (`set_config(..., true)`, i.e. `SET LOCAL`
semantics: it dies with the transaction and cannot leak through the pool):

* `mark_system(db, reason)` / `system_session(reason, factory)` - job-owned sessions (relay, worker, gauges). An
  `after_begin` listener re-applies the flag at each transaction of a marked session (the relay commits per batch).
* `system_scope(db, reason)` - a block on an existing session; cleared on exit.
* `reason` must be in the fixed allow-list `SYSTEM_REASONS`; anything else raises `ValueError`. Every use increments
  `aurora_rls_system_scope_total{reason}` and is logged (`event=rls_system_scope`; debug level for the two
  per-second loops, info otherwise).
* No request-derived value reaches the flag: reasons are string literals at named call sites, and a test scans
  `app/*.py` to prove nothing else writes the setting. Hostile headers/query params on a request are asserted to
  change nothing.

Why not a separate BYPASSRLS role (option a)? It is the stronger design against SQL injection (the app role itself
could, via injected SQL, run `set_config('app.rls_system','on',true)`), but needs a second DB role, secret and
connection pool provisioned in every environment, a system engine plumbed through the relay, worker, gauges, kernel
stores and the invitation request path, and the request-path cases (invitation lookup, bootstrap) would need a
second connection per request. Option (b) closes the actual defect (code that forgets to scope) without new
deployment prerequisites. Residual risk and the hardening path to (a) are listed below.

### User scope (memberships)

Login, `/api/me`, `get_membership` and the user-security audit fan-out read the authenticated user's memberships
BEFORE any organization is chosen. `set_rls_user(db, user_id)` (also in `app/rls_system.py`) sets
`app.current_user_id` from verified credentials only: after the JWT/session check in `current_user`, and inside
`audit_user_security_event` (callers pass the authenticated user's id; the OIDC router uses the same function). The
`memberships` policy lets that user read and create ONLY rows with its own `user_id`; it never exposes another user's
row, and tenant-level reads still need the org setting.

## System paths changed (and why each needs cross-tenant access)

| Path | Reason (`SYSTEM_REASONS`) | Why |
|---|---|---|
| `outbox_relay.run_relay_loop` | `outbox_relay` | publishes every tenant's outbox rows |
| `metrics.DbGaugesCollector` | `metrics_gauges` | scrape-time counts across tenants (backlog, active kill switches); no tenant ids exposed |
| `kernel_stores.PgKillSwitchStore.set_global` | `kernel_global_kill` | the global row has `tenant_id ''`, it belongs to no tenant. Reads need no flag. |
| `software_worker.process_one` | `software_worker` | claims `approved_waiting_for_worker` runs of any tenant |
| `software_test_service.record_test_result` | `software_test_service` | CLI addressed by run id |
| `api.process_overdue_notifications` | `overdue_notifications` | scheduler scanning all tenants' tasks/memberships |
| `enterprise_core.purge_expired_idempotency` | `idempotency_purge` | TTL sweep across tenants |
| `api.accept_invitation` (lookup only) | `invitation_token_lookup` | the row is found by the secret token hash before the tenant is known; the scope ends before the tenant-scoped, locked state change |
| `api.bootstrap` (owner membership insert) | `bootstrap` | first owner on an empty system, behind the setup token |

Already per-tenant (no change): audit chain verification (`integrity_jobs`), anchoring (`audit_anchor`), sealing
(`audit_seal`) list organizations from `companies` (no RLS) and scope one session per organization with
`set_rls_org`. Kernel stores for kill switches/allow-lists scope each operation to its tenant. Login, `/api/me` and
OIDC use the user scope; `users`, `companies` and the OIDC tables carry no policy. Migrations run as the owner
role (superuser/BYPASSRLS), not the app role.

## Rollout and rollback

* No feature switch: the migration IS the switch. Deploy the code first (system scopes are harmless under loose
  policies), then `alembic upgrade head`.
* If an unmigrated path is found in production (symptom: an empty list or `new row violates row-level security
  policy`), rollback is `alembic downgrade 0040_oidc_sso`, which restores the loose policies of 0024..0039 exactly
  (global kill-switch split policies of 0032 and the strict allow-list included). No code change is needed.
* The startup check (`enforce_rls_role`) is unchanged (role flags, RLS enabled+forced, policy present).
* Monitor `aurora_rls_system_scope_total{reason}`: unexpected reasons or growth outside relay/gauges is a signal.

## Tests

`tests/test_strict_rls.py` (PostgreSQL, real NOSUPERUSER NOBYPASSRLS role; SQLite helper test): unset org returns
zero rows on every table of `RLS_PROTECTED_TABLES` (except the global kill-switch row) and rejects/ignores writes;
org A sees only A; memberships user scope; system scope works only through the helper, is transaction-local and
leaves no residue on pooled connections; a request cannot enable it; every scope is counted and logged; the global
kill switch stays visible to tenants and is writable only as system; every policy is checked structurally in
`pg_policies`.

Evidence (PostgreSQL 55432, real app role; SQLite = same files with no TEST_DATABASE_URL/DATABASE_URL):

* `tests/test_strict_rls.py` + `tests/test_oidc_sso.py`: 44 passed (PG).
* persistence_increment4, legacy tasks/software/finance-crm/members RLS files, members suspension/invitations 10d/e,
  oidc: 72 passed (PG; the one error was test-order pollution of `test_oidc_sso`, which passes alone).
* enterprise_increment2, increment5_operations, audit_integrity_increment6 (after fixes below): all passed (PG).
* inc6 rest, audit anchoring, review_4_6, increment3_fixes, migration_chain (incl. downgrade to 0021 and re-upgrade
  through 0041), kill-switch admission, legacy agent kill switch, kernel_integration: 213 passed (PG).
* Final recheck after the last helper change: strict_rls + increment5 + 10d/e + legacy tasks RLS: 65 passed (PG).
* SQLite: the same files, 249 passed, 204 skipped (PostgreSQL-only tests).

Existing tests that asserted the loose behaviour were updated (unscoped session now sees 0 rows, the explicit system
scope sees all): test_enterprise_increment2 (2 places), test_legacy_{software_rls_increment7,tasks_rls_increment8,
finance_crm_rls_increment9,members_rls_increment10}; `add_events` in test_audit_integrity_increment6 now scopes
its writer with `set_rls_org`.

## Residual risks

* **SQL injection / a compromised app process** can run `set_config('app.rls_system','on',true)` itself, because
  the app role is allowed to set custom GUCs. Strict RLS removes the "forgot to scope" class, not that one. Hardening
  path: option (a), a dedicated BYPASSRLS role used only by the `system_session` factory, or gating the flag on a
  secret whose hash is stored in the database.
* `app.current_user_id` is likewise forgeable by injected SQL; it only widens `memberships` to rows of the chosen
  user.
* New tenant tables must be added to `RLS_PROTECTED_TABLES` and get a strict policy; a table without RLS is not
  covered. The startup check verifies policy presence, not its text; `test_pg_policies_are_strict_*` guards the text.
* `invitation_token_lookup` and `bootstrap` run a short system scope inside a request handler; they are bounded to
  one query / one insert and take no request-derived reason.
* The test-database owner role is a superuser, so RLS is only exercised by tests that wire a real app role
  (`role_env`); production must run the API as NOSUPERUSER NOBYPASSRLS (already enforced at startup).
