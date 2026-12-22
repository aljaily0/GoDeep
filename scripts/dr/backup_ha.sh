#!/usr/bin/env bash
set -Eeuo pipefail
# DATABASE_URL must connect as the dedicated read-only BYPASSRLS role "aurora_backup" (ha/postgres/provision_ha_roles.sql),
# e.g. postgresql://aurora_backup:<password>@haproxy:5432/ai_business_os . pg_dump runs with row_security=off, which fails on
# the FORCE ROW LEVEL SECURITY tables for any role that is neither superuser nor BYPASSRLS (the Patroni "aurora" owner and
# the app role "aurora_app" both fail). A SQLAlchemy "+psycopg" driver suffix is stripped for pg_dump.
: "${DATABASE_URL:?Set DATABASE_URL to the HAProxy write endpoint, as the aurora_backup role}"
DATABASE_URL="${DATABASE_URL/postgresql+psycopg:/postgresql:}"
BACKUP_DIR="${BACKUP_DIR:-./backups/aurora-ha}"
RETENTION_DAYS="${RETENTION_DAYS:-30}"
mkdir -p "$BACKUP_DIR"
command -v pg_dump >/dev/null || { echo 'pg_dump is required' >&2; exit 2; }
command -v sha256sum >/dev/null || { echo 'sha256sum is required' >&2; exit 2; }
# Pre-flight (skip with SKIP_ROLE_CHECK=YES, or when psql is not installed): refuse a role that cannot dump FORCE-RLS tables.
if [[ "${SKIP_ROLE_CHECK:-NO}" != YES ]] && command -v psql >/dev/null; then
  role_ok="$(psql "$DATABASE_URL" -X -A -t -c "select rolsuper or rolbypassrls from pg_roles where rolname = current_user" 2>/dev/null || true)"
  if [[ "$role_ok" != t ]]; then
    echo 'Refusing to back up: could not confirm that the connecting role is a superuser or has BYPASSRLS (use the aurora_backup role; see docs/04-operations/runbooks/runbook-database-restore.md)' >&2
    exit 3
  fi
fi
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
file="$BACKUP_DIR/aurora-${stamp}.dump"
pg_dump "$DATABASE_URL" --format=custom --no-owner --no-acl --file="$file"
sha256sum "$file" > "$file.sha256"
printf 'created_at_utc=%s\nfile=%s\n' "$stamp" "$(basename "$file")" > "$file.meta"
find "$BACKUP_DIR" -type f -mtime "+$RETENTION_DAYS" -delete
echo "Backup created: $file"
