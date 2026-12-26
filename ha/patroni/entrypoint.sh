#!/bin/sh
set -eu
: "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is required}"
: "${PATRONI_SUPERUSER_PASSWORD:?PATRONI_SUPERUSER_PASSWORD is required}"
: "${PATRONI_REPLICATION_PASSWORD:?PATRONI_REPLICATION_PASSWORD is required}"
: "${PATRONI_RESTAPI_USERNAME:?PATRONI_RESTAPI_USERNAME is required}"
: "${PATRONI_RESTAPI_PASSWORD:?PATRONI_RESTAPI_PASSWORD is required}"
: "${PATRONI_ETCD3_USERNAME:?PATRONI_ETCD3_USERNAME is required}"
: "${PATRONI_ETCD3_PASSWORD:?PATRONI_ETCD3_PASSWORD is required}"
# TLS material (mounted read-only at /etc/aurora-tls: tls.crt, tls.key, ca.crt). PostgreSQL refuses a private key that
# is group/world readable or owned by someone else, and a bind mount from the host cannot be chmod-ed, so copy it.
# Fail closed: no certificate, no start (there is no plaintext mode).
tls_src=/etc/aurora-tls
tls_dst=/tmp/tls
for f in tls.crt tls.key ca.crt; do
  [ -s "$tls_src/$f" ] || { echo "missing TLS file $tls_src/$f (run ha/tls/gen-dev-certs.sh or mount your PKI certificates; see docs/04-operations/high-availability/HA_TLS.md)" >&2; exit 1; }
done
umask 077
mkdir -p "$tls_dst"
cp "$tls_src/tls.crt" "$tls_src/tls.key" "$tls_src/ca.crt" "$tls_dst/"
chmod 0600 "$tls_dst/tls.key"
chmod 0644 "$tls_dst/tls.crt" "$tls_dst/ca.crt"
template="$1"
rendered="/tmp/patroni.yml"
envsubst '${POSTGRES_PASSWORD} ${PATRONI_SUPERUSER_PASSWORD} ${PATRONI_REPLICATION_PASSWORD} ${PATRONI_RESTAPI_USERNAME} ${PATRONI_RESTAPI_PASSWORD} ${PATRONI_ETCD3_USERNAME} ${PATRONI_ETCD3_PASSWORD}' < "$template" > "$rendered"
exec patroni "$rendered"
