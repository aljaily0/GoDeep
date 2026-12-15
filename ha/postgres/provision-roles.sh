#!/bin/sh
# One-shot wrapper for provision_ha_roles.sql: wait until the write endpoint (HAProxy -> Patroni leader) accepts
# writes, then provision. Credentials come from the PG*/AURORA_* environment; nothing is echoed.
# The role passwords are turned into SCRAM-SHA-256 verifiers HERE (scram_verifier.py) and only the verifiers reach
# the SQL, so no plaintext password appears in statement text (pg_stat_activity, server log) (V6-18).
set -eu
# psql 16 ignores the exit status of \quit, so refuse here too (non-zero exit fails the one-shot service).
: "${AURORA_MONITOR_DB_PASSWORD:?AURORA_MONITOR_DB_PASSWORD is required}"
: "${AURORA_BACKUP_DB_PASSWORD:?AURORA_BACKUP_DB_PASSWORD is required}"
[ "$AURORA_MONITOR_DB_PASSWORD" != "$AURORA_BACKUP_DB_PASSWORD" ] || { echo "monitor and backup passwords must differ" >&2; exit 3; }
here=$(dirname "$0")
AURORA_MONITOR_DB_VERIFIER=$(python3 "$here/scram_verifier.py" AURORA_MONITOR_DB_PASSWORD)
AURORA_BACKUP_DB_VERIFIER=$(python3 "$here/scram_verifier.py" AURORA_BACKUP_DB_PASSWORD)
export AURORA_MONITOR_DB_VERIFIER AURORA_BACKUP_DB_VERIFIER
unset AURORA_MONITOR_DB_PASSWORD AURORA_BACKUP_DB_PASSWORD
tries=0
until [ "$(psql -X -tAc 'SELECT NOT pg_is_in_recovery()' 2>/dev/null || true)" = "t" ]; do
  tries=$((tries + 1))
  if [ "$tries" -ge 90 ]; then
    echo "write endpoint did not become a writable primary within ~3 minutes" >&2
    exit 1
  fi
  sleep 2
done
exec psql -X -v ON_ERROR_STOP=1 -f /opt/ha/provision_ha_roles.sql
