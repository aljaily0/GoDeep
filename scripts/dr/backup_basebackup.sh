#!/usr/bin/env bash
set -Eeuo pipefail
: "${PATRONI_REPLICATION_PASSWORD:?Set the replication password from .env.ha}"
PGHOST="${PGHOST:-localhost}"
PGPORT="${PGPORT:-5432}"
BACKUP_DIR="${BASE_BACKUP_DIR:-./backups/aurora-ha/base}"
mkdir -p "$BACKUP_DIR"
command -v pg_basebackup >/dev/null || { echo 'pg_basebackup is required' >&2; exit 2; }
command -v sha256sum >/dev/null || { echo 'sha256sum is required' >&2; exit 2; }
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
export PGPASSWORD="$PATRONI_REPLICATION_PASSWORD"
pg_basebackup -h "$PGHOST" -p "$PGPORT" -U replicator -D "$tmp/data" \
  --format=plain --wal-method=stream --checkpoint=fast --progress
archive="$BACKUP_DIR/basebackup-${stamp}.tar.gz"
tar -C "$tmp/data" -czf "$archive" .
sha256sum "$archive" > "$archive.sha256"
printf 'created_at_utc=%s\nsource=%s:%s\n' "$stamp" "$PGHOST" "$PGPORT" > "$archive.meta"
unset PGPASSWORD
echo "Base backup created: $archive"
