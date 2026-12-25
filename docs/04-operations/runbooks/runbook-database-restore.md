# Runbook: PostgreSQL restore

Evidence status: the logical dump -> restore -> verify path is exercised by `ha/dr-drill/restore_drill.sh` against throwaway containers (results in `ha/dr-drill/evidence/` and in the observability agent report). **Not exercised** (no live run exists, see `AURORA_PHASE_11_VALIDATION_REPORT_AR.md`): base backup + WAL PITR (`scripts/dr/backup_basebackup.sh`, `restore_pitr.sh`), Patroni failover, offsite sync, multi-host restore. RTO/RPO targets are **not defined**; they must be set with the organization and then proven by timing drills.

## Decide what you are doing
1. Data corruption/loss, database up: restore into a NEW empty database/instance, verify, then cut over. Do not restore over the live database.
2. Whole instance lost: provision a fresh instance (Patroni cluster or single node), then restore.
3. Need a point in time between backups: WAL-based PITR (`scripts/dr/restore_pitr.sh`; unproven here). Logical dumps only give the dump instant.

## Preconditions
- Backups of the HA cluster are taken as `aurora_backup` (see Known risks). Pick the newest backup that **verifies**: `python backend/backup_database.py verify <file>` (checks `<file>.sha256`, decrypts, runs `pg_restore --list`). `restore` requires the checksum file and rejects a mismatch. Encrypted archives need `BACKUP_ENCRYPTION_KEY_FILE` or `BACKUP_ENCRYPTION_KEY`; see `../backup/BACKUP_AND_RESTORE.md`.
- Stop writers (API, workers, relay) or point them away: `docker compose stop backend worker distributed-worker` so nothing writes to the old database during cutover.
- Keep the damaged database untouched until the restored one is accepted (forensics, audit chain comparison).

## Procedure (logical dump, as drilled)
1. New empty target: `createdb ai_business_os_restore` (as the owner/superuser role).
2. Restore (as the owner/superuser, NOT as `aurora_backup`, which is read-only): `python backend/backup_database.py restore "<owner DATABASE_URL to the restore db>" <dump>` which runs `pg_restore --exit-on-error --no-owner --no-acl`. (Alternative with confirmation guard: `CONFIRM_RESTORE=YES scripts/dr/restore_dump.sh <dump> <url>`; note it uses `--clean --if-exists` so only point it at a dedicated empty database.)
3. **Re-provision the application role** (the dump has no owner/ACL information): as the owner, with `AURORA_APP_DB_USER` / `AURORA_APP_DB_PASSWORD` set: `psql -v ON_ERROR_STOP=1 -f backend/db/provision_app_role.sql`. Without this the API either cannot read the tables or (if it runs as the owner) the strict RLS startup check refuses to start (`runbook-rls-role-misconfiguration.md`).
4. Migration level: `alembic upgrade head` as the owner (no-op if the dump is current).
5. **Verify** before cutover:
   - Row counts of key tables vs the expectation/last known numbers (`ha/dr-drill/drill_data.py snapshot` produces counts + md5 + sequences for a database URL).
   - Audit chain for **every** organization: `GET /api/v1/organizations/{id}/audit-events/verify` for each `SELECT id FROM companies`, or call `verify_audit_chain` as the drill does. Expect `valid: true`. Failure: `runbook-audit-chain-verification-failure.md`.
   - Outbox: `SELECT count(*) FROM outbox_events WHERE published_at IS NULL AND dead_lettered_at IS NULL;` events not yet published at backup time are re-published after restore (at-least-once; consumers dedupe on `event_id`). Events published **after** the backup instant are republished or lost from the database's point of view: expect duplicates downstream.
   - Redis state is not part of the dump: job streams/heartbeats rebuild; `aurora:events` consumers may see a replay.
6. Cut over: point `DATABASE_URL` (API/workers as `aurora_app`) at the restored database; start API, then workers; check `/health/ready`.
7. Take a fresh backup of the restored database and verify it.

## Time budget
Do not guess: measured numbers from the latest drill are in the drill evidence (`timings.json`) and are for the seeded volume only on a developer machine. Re-run the drill on production-sized data to get a meaningful figure.

## Known risks to check before you need this
- `pg_dump` disables row security (`row_security=off`); a role that is neither superuser nor BYPASSRLS errors on the FORCE-RLS tables. In the HA stack the Patroni `aurora` owner (`login, createrole, createdb`) and the app role `aurora_app` both fail. The HA increment therefore provisions a dedicated read-only role **`aurora_backup`** (LOGIN, BYPASSRLS, connection limit 3, `default_transaction_read_only=on` as a cosmetic default; since V6-04 it holds only `USAGE` on schema `public`, `SELECT` on its tables/sequences and default privileges for future tables of the owner role `aurora`, and is NOT a member of `pg_read_all_data`, which would also expose `pg_authid` password verifiers. Write protection relies on the ABSENCE of write grants (to the role and to PUBLIC), not on `default_transaction_read_only`, which the role can `SET` off: never grant it more) with `ha/postgres/provision_ha_roles.sql` (one-shot service `ha-db-provision` in `docker-compose.ha.yml`; password `AURORA_BACKUP_DB_PASSWORD`). The compose `backup` service and `scripts/dr/backup_ha.sh` must connect as that role: `DATABASE_URL=postgresql://aurora_backup:<password>@haproxy:5432/ai_business_os`. `backup_ha.sh` checks (when `psql` exists) that the role is superuser/BYPASSRLS and exits 3 otherwise. The role can read all application data (all tenants, BYPASSRLS) but not role password verifiers: keep its password only in the backup job's environment, and protect the dump files accordingly. Its role-level behaviour (dump works, writes are refused) was verified on throwaway PostgreSQL; the live HA stack (Patroni/HAProxy path) was **not** exercised.
- The dump is taken with `--no-owner --no-acl`, so a restored database has **no application grants**: always re-run `backend/db/provision_app_role.sql` after restore (procedure step 3). `aurora_backup` itself is a cluster-level role and is not part of the dump; on a fresh cluster re-run `ha-db-provision`.
- `scheduled_backup.py` has no alert when it fails (log only) and no offsite copy by default.
- Backups are only as good as their last restore test; schedule the drill (monthly suggested; owners to decide).
