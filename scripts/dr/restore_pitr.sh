#!/usr/bin/env bash
set -Eeuo pipefail
archive="${1:?Usage: restore_pitr.sh basebackup.tar.gz 'YYYY-MM-DD HH:MM:SS+00' empty-PGDATA wal-archive-dir}"
target_time="${2:?Recovery target timestamp with timezone is required}"
PGDATA="${3:?Dedicated empty PGDATA path is required}"
WAL_ARCHIVE_DIR="${4:?WAL archive directory is required}"
[[ "$(id -un)" == postgres ]] || { echo 'Run this script as the postgres OS user' >&2; exit 2; }
command -v pg_ctl >/dev/null || { echo 'pg_ctl is required' >&2; exit 2; }
"$(dirname "$0")/verify_basebackup.sh" "$archive"
[[ -d "$WAL_ARCHIVE_DIR" ]] || { echo 'WAL archive directory not found' >&2; exit 3; }
mkdir -p "$PGDATA"
[[ -z "$(find "$PGDATA" -mindepth 1 -maxdepth 1 -print -quit)" ]] || {
  echo 'Refusing to overwrite a non-empty PGDATA directory' >&2; exit 4;
}
tar -xzf "$archive" -C "$PGDATA"
rm -f "$PGDATA/standby.signal"
cat >> "$PGDATA/postgresql.auto.conf" <<RECOVERY
restore_command = 'cp "$WAL_ARCHIVE_DIR"/%f %p'
archive_command = ''
recovery_target_time = '$target_time'
recovery_target_action = 'promote'
RECOVERY
touch "$PGDATA/recovery.signal"
pg_ctl -D "$PGDATA" -l "$PGDATA/pitr-restore.log" start
echo 'PITR instance started. Validate data consistency and application behavior before any cutover.'
