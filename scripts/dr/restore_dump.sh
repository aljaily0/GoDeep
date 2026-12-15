#!/usr/bin/env bash
set -Eeuo pipefail
file="${1:?Usage: restore_dump.sh backup.dump target-empty-database-url}"
target="${2:?A dedicated empty recovery database URL is required}"
[[ "$target" == *"localhost"* || "$target" == *"127.0.0.1"* || "${ALLOW_REMOTE_RESTORE:-NO}" == "YES" ]] || {
  echo 'Refusing remote restore without ALLOW_REMOTE_RESTORE=YES' >&2; exit 3;
}
"$(dirname "$0")/verify_backup.sh" "$file"
cat <<'NOTICE'
WARNING: pg_restore --clean can replace objects in the target database.
Use a dedicated, verified recovery database. The script will not drop the database itself.
NOTICE
: "${CONFIRM_RESTORE:?Set CONFIRM_RESTORE=YES after verifying the target database}"
[[ "$CONFIRM_RESTORE" == YES ]] || exit 4
pg_restore --clean --if-exists --no-owner --no-acl --dbname="$target" "$file"
echo 'Logical restore command completed. The dump has no owners/ACLs: re-run backend/db/provision_app_role.sql as the owner (AURORA_APP_DB_USER/AURORA_APP_DB_PASSWORD set), then run application-level integrity checks before cutover.'
