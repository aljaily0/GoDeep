# Runbook: RLS role misconfiguration (tenant isolation at risk)

Detection today:
- **Strict environments** (anything other than `test|development|dev|local`, `enterprise_core.is_strict_environment`, `:524-527`): the API refuses to start. `enforce_rls_role` (`backend/app/enterprise_core.py:552-575`, called from the startup hook `backend/app/api.py:112-117`) raises `RuntimeError` when the connected role is a superuser or has BYPASSRLS, when a protected table has RLS not enabled+forced or no `tenant_isolation` policy, or when the check itself cannot run (database unreachable). Symptom: crash-looping API container, `up{job="ai-business-os-api"} == 0` (alert `AuroraApiTargetDown`). There is no dedicated metric or ERROR log line (R1-R4 in `required-instrumentation.md`).
- **Relaxed environments** only log a WARNING `Row-Level Security is not enforced (...)`.
- The check runs **only at startup**: a role altered to SUPERUSER/BYPASSRLS later is not noticed.

Messages and meaning (`rls_role_problems` `:507-515`, `rls_policy_problems` `:530-549`): `superuser`, `bypassrls`, `role_unknown`, `rls_table_missing:<t>`, `rls_not_forced:<t>`, `rls_policy_missing:<t>`. Protected tables: `RLS_PROTECTED_TABLES` (`:519-521`).

## 1. Triage
```
docker compose logs --tail 100 backend      # find the RuntimeError text
```
Which DATABASE_URL does the failing service use? Compose uses the **owner** role `aurora` only for `migrate` / `backup` / `distributed-worker`-style maintenance paths and the **application role** (`AURORA_APP_DB_USER`, default `aurora_app`) for the API and workers (`docker-compose.yml:29,64,89,124,146`). Confirm what the failing service connects as, then, as the owner:
```sql
SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname IN ('aurora','aurora_app');
SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relname IN ('enterprise_audit_events','enterprise_audit_heads','enterprise_approvals','outbox_events','idempotency_records','tasks','kernel_agent_executions','kernel_kill_switches','kernel_tenant_allowlists');
SELECT tablename, policyname FROM pg_policies WHERE policyname = 'tenant_isolation' ORDER BY 1;
```

## 2. Fix by cause
- **App connects as owner/superuser** (typical after a restore, a new environment, or an HA bootstrap where the application user was created with the owner credentials): run the provisioning script as the owner after migrations (`backend/db/provision_app_role.sql`; compose runs it as the `db-provision` job): needs `AURORA_APP_DB_USER` and `AURORA_APP_DB_PASSWORD`, creates/alters the role as `NOSUPERUSER NOBYPASSRLS`, grants DML only and revokes UPDATE/DELETE/TRUNCATE on the audit event table. Then point `DATABASE_URL` of the API/worker at that role and restart.
- **`rls_not_forced` / `rls_policy_missing` / `rls_table_missing`**: migrations are not applied or were partially applied (restore from a dump taken before migrations 0024/0025/0027, or `alembic_version` out of sync). Run `alembic upgrade head` as the owner and re-run the provisioning script. Do not create policies by hand.
- **Database unreachable during the check**: this is an availability incident, follow `runbook-api-outage.md`.
- **Role gained BYPASSRLS later** (nobody notices at runtime): `ALTER ROLE aurora_app NOBYPASSRLS NOSUPERUSER;` then investigate who changed it (database logs, change records); treat as a security incident because tenants' data could have been read/written across organizations while it was in effect.

## 3. Never do this
Never set the environment to `development` to make the API start, never run the API as the owner/superuser, never `ALTER TABLE ... NO FORCE ROW LEVEL SECURITY`. Each silently turns tenant isolation into application-code-only (ADR-0002).

## 4. Verify
API starts and `/health/ready` is 200. Prove isolation with the repository's own tests against a disposable PostgreSQL (`backend/tests/test_persistence_increment4.py`, tests prefixed `pg_`; they need `TEST_DATABASE_URL`) rather than manual cross-tenant queries on production.

## 5. After restores
`pg_dump --no-owner --no-acl` (used by `backend/backup_database.py` and `ha/dr-drill/restore_drill.sh`) drops ownership and grants but keeps RLS flags and policies. After **every** restore you must re-run `provision_app_role.sql` (see `runbook-database-restore.md`).
