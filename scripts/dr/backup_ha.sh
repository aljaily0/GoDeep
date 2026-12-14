#!/usr/bin/env bash
set -Eeuo pipefail
: "${DATABASE_URL:?Set DATABASE_URL to the HAProxy write endpoint}"
BACKUP_DIR="${BACKUP_DIR:-./backups/aurora-ha}"
RETENTION_DAYS="${RETENTION_DAYS:-30}"
mkdir -p "$BACKUP_DIR"
command -v pg_dump >/dev/null || { echo 'pg_dump is required' >&2; exit 2; }
command -v sha256sum >/dev/null || { echo 'sha256sum is required' >&2; exit 2; }
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
file="$BACKUP_DIR/aurora-${stamp}.dump"
pg_dump "$DATABASE_URL" --format=custom --no-owner --no-acl --file="$file"
sha256sum "$file" > "$file.sha256"
printf 'created_at_utc=%s\nfile=%s\n' "$stamp" "$(basename "$file")" > "$file.meta"
find "$BACKUP_DIR" -type f -mtime "+$RETENTION_DAYS" -delete
echo "Backup created: $file"
