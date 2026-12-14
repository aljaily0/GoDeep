#!/bin/sh
set -eu
: "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is required}"
: "${PATRONI_SUPERUSER_PASSWORD:?PATRONI_SUPERUSER_PASSWORD is required}"
: "${PATRONI_REPLICATION_PASSWORD:?PATRONI_REPLICATION_PASSWORD is required}"
template="$1"
rendered="/tmp/patroni.yml"
envsubst '${POSTGRES_PASSWORD} ${PATRONI_SUPERUSER_PASSWORD} ${PATRONI_REPLICATION_PASSWORD}' < "$template" > "$rendered"
exec patroni "$rendered"
