#!/usr/bin/env bash
set -Eeuo pipefail
file="${1:?Usage: verify_backup.sh /path/to/backup.dump}"
test -s "$file"
sha256sum --check "$file.sha256"
command -v pg_restore >/dev/null || { echo 'pg_restore is required' >&2; exit 2; }
pg_restore --list "$file" >/dev/null
echo 'Backup checksum and archive catalog: PASS'
