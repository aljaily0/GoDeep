# Backup and restore (Phase 7, work package 5)

Scope: the single-node compose `backup` service (`backend/scheduled_backup.py` + `backend/backup_database.py`).
Numbers below were measured on 2026-12-25 on the `aurora-p7` development stack (Windows, Docker Desktop, 4 GB RAM).
They describe that dataset and host only. They are not an SLA.

## Status

| Item | Status |
|---|---|
| Encrypted backup through the compose `backup` service | EXECUTED |
| Fail-closed backup without a key (production) | EXECUTED |
| Restore into an isolated PostgreSQL 16, role re-provisioning, counts / RLS / policies / tenant check | EXECUTED |
| Restore failures: wrong key, no key, corrupted archive, missing checksum, missing archive | EXECUTED |
| Backup with an unreachable database | EXECUTED |
| Retention (real `pg_dump`, aged files in a scratch directory) | EXECUTED |
| Health check command: recent dump healthy, 26-hour-old dump unhealthy | EXECUTED (Docker's own 5-minute health status not observed) |
| Audit-chain verification and application cut-over on the restored database | NOT EXECUTED |
| HA stack (`docker-compose.app-ha.yml`), `scripts/dr/*`, PITR, offsite copy | NOT EXECUTED |

## What a backup is

- `pg_dump --format=custom --no-owner --no-acl`, taken as the owner role `aurora`.
- Encrypted with AES-256-GCM. Layout: `AURENC01` | 12-byte nonce | ciphertext | 16-byte tag. The file keeps the
  `.dump` name. Plaintext is written only to a private temporary directory inside the job container, never to the
  backup volume.
- `<archive>.sha256` holds the SHA-256 of the stored (encrypted) file.
- Restore requires the checksum file and verifies it, then authenticates the whole archive (GCM tag) before
  `pg_restore` reads any of it. A checksum alone does not stop an attacker who can rewrite both files; the tag does.
- `scripts/dr/backup_ha.sh` does **not** encrypt.

## Key management

- 32 random bytes as 64 hex characters or base64 (a key file may also hold the raw bytes).
  Generate: `openssl rand -hex 32`.
- `BACKUP_ENCRYPTION_KEY_FILE` (preferred) or `BACKUP_ENCRYPTION_KEY`. The file wins.
- Required when `ENVIRONMENT=production` (the compose service sets it) or `BACKUP_ENCRYPTION_REQUIRED=true`. Without
  a usable key no backup is produced. **An existing deployment must configure a key before upgrading.**
- Do not put the key in `backend/.env`: the API and worker services load that file too. Mount a file for the backup
  service only, in a local compose override:

```yaml
services:
  backup:
    environment:
      BACKUP_ENCRYPTION_KEY_FILE: /run/secrets/backup_key
    volumes:
      - ./secrets/backup_key:/run/secrets/backup_key:ro   # readable by uid 100 (user "app")
```

- Keep a copy of the key **away from the backups and the host**. A lost key means every encrypted backup is lost.
- There is no key id or rotation tooling: after changing the key, keep the old one until its archives have expired.
- A plaintext archive made before encryption is refused in production unless `BACKUP_ALLOW_PLAINTEXT_RESTORE=true`.

## Schedule, retention, RPO

- Configured: `BACKUP_INTERVAL_SECONDS=86400` (default, minimum 3600), `BACKUP_RETENTION_DAYS=14`.
- The job backs up at start, then sleeps the interval **after** each run. A failure is only logged and retried after a
  full interval. Nothing alerts on a failed or stale backup.
- **RPO is therefore up to 24 hours plus the backup duration while every run succeeds**, and grows by 24 hours per
  failed run. There is no WAL archiving in this stack.
- The `backup` service is not left running on the measured stack: until it is started, there is no scheduled backup.
- Retention runs only after a successful backup. It deletes `ai-business-os-*.dump` files (and their checksum files)
  whose modification time is older than the retention period. Other files are never deleted.
- The archives are on the `postgres_backups` volume of the same host. Copy them off the host; that is not automated.

## Measured (this dataset only)

Source: database 13.7 MB, 67 tables, 241 rows each in `notifications`, `processed_events`, `outbox_events`.

| Measure | Value |
|---|---|
| Backup (dump + encrypt + verify), first run | 42.90 s (busy host) |
| Backup, second run of the service | about 6 s from container start to "verified" |
| Encrypted archive (first / second) | 417,863 / 435,155 bytes, 712 TOC entries |
| Verify (checksum + decrypt + `pg_restore --list`) | 0.11 s |
| Restore (checksum + decrypt + `pg_restore`) | 89.35 s (102.30 s including client container start) |
| Role re-provisioning | 10.01 s |
| Validation (counts, RLS, policies, tenant check) | 18.54 s |
| **Measured RTO, data layer** | **about 131 s** (102.30 + 10.01 + 18.54) |

The RTO figure excludes: noticing the failure, deciding, creating the PostgreSQL instance, audit-chain verification,
and repointing and restarting the application. It was taken with the backup file already on a local volume.

### Restore validation (restored vs. source snapshot taken after the backup)

- Row counts of all 67 tables, `alembic_version` (`0051_notifications_rls`), RLS enabled 45 / forced 45, and the hash
  of 48 policy definitions: identical (empty diff).
- `aurora_app` after `provision_app_role.sql`: `rolsuper=f`, `rolbypassrls=f`; no `UPDATE` on
  `enterprise_audit_events`, no `SELECT` on `alembic_version`, no `CREATE` on `public`.
- As `aurora_app`: no tenant context gives 0 notifications and 0 outbox events; own organisation gives 241
  notifications; a foreign organisation id gives 0 rows and updates 0 rows; a cross-tenant insert is rejected by
  row-level security. The source has one organisation, so the foreign id is a non-existent one.

**Gap (same on source and restore):** `departments`, `agents`, `automation_rules`, `knowledge_documents` and
`outbox_requeue_events` have a tenant column but no forced row-level security. `aurora_app` reads all 6 `departments`
rows with no tenant context; isolation for these tables depends on the application.

### Failure tests (real client binaries)

| Case | Exit | Seconds | Result |
|---|---|---|---|
| Restore with wrong key | 1 | 1.77 | decryption failed |
| Restore without a key | 1 | 1.30 | refused |
| Corrupted archive | 1 | 1.36 | checksum mismatch |
| Corrupted archive with rewritten checksum | 1 | 1.23 | GCM tag rejected |
| Missing checksum file | 1 | 1.49 | refused |
| Missing archive | 1 | 2.05 | refused |
| Backup, database container stopped | 1 | 1.91 | host name not resolved, no file left |
| Backup, bad host name | 1 | 5.67 | host name not resolved, no file left |
| Backup, connection refused | 1 | 1.71 | no file left |
| `scheduled_backup.run_once`, database stopped | 1 | 1.59 | exception, no file left |

The restore target database for these cases had 0 tables afterwards. A silently dropping network (connect timeout)
was not tested.

## Restore

1. Create a new, empty PostgreSQL 16 instance. Never restore over the live database.
2. With the key configured, as the owner role:
   `python backup_database.py restore "<owner DATABASE_URL of the empty database>" /backups/<archive>.dump`
3. Roles and grants are **not** in the dump. As the owner, with `PG*` variables pointing at the restored database and
   `AURORA_APP_DB_USER` / `AURORA_APP_DB_PASSWORD` set: `psql -v ON_ERROR_STOP=1 -f db/provision_app_role.sql`.
4. Check before cut-over: `alembic_version` (expected `0051_notifications_rls`), row counts, `relforcerowsecurity`
   (45 tables and 48 policies on the measured source), `aurora_app` is `NOSUPERUSER NOBYPASSRLS`, and a query as
   `aurora_app` without `app.current_org_id` returns no tenant rows.
5. Follow `../runbooks/runbook-database-restore.md` for stopping writers, audit-chain verification and cut-over.

## Compose notes

The image has no `/backups` directory, so a new named volume was root-owned and the job (user `app`) could not write:
`pg_dump: error: could not open output file ... Permission denied`. The `backup` service now fixes the mount point's
ownership as root and drops to `app` with `setpriv`. The same change was applied to `docker-compose.app-ha.yml`
(not executed there).

The image's HTTP health check does not fit this job. The service now reports healthy when a dump finished within the
interval plus one hour (`find` on the checksum files). It reflects dump and encryption, not the later
`pg_restore --list` check, and it alerts nobody.
