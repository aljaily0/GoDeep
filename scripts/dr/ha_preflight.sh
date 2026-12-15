#!/usr/bin/env bash
set -Eeuo pipefail
: "${PATRONI_API_BASES:=http://localhost:8008,http://localhost:8009,http://localhost:8010}"
: "${ETCD_ENDPOINTS:=http://localhost:2379,http://localhost:2381,http://localhost:2382}"
# etcd client authentication is enabled in the HA stack (V6-08): export ETCD_USER=root:<ETCD_ROOT_PASSWORD> (etcdctl
# reads ETCDCTL_USER); it is never passed on the command line. Patroni GET /health needs no credentials.
[[ -z "${ETCD_USER:-}" ]] || export ETCDCTL_USER="$ETCD_USER"
command -v curl >/dev/null
command -v etcdctl >/dev/null
healthy=0
IFS=',' read -ra bases <<< "$PATRONI_API_BASES"
for base in "${bases[@]}"; do
  code="$(curl -sS -o /dev/null -w '%{http_code}' "$base/health" || true)"
  [[ "$code" == 200 ]] && ((healthy+=1)) || true
done
(( healthy >= 1 )) || { echo 'No healthy Patroni REST endpoint found' >&2; exit 1; }
etcdctl --endpoints="$ETCD_ENDPOINTS" endpoint health
etcdctl --endpoints="$ETCD_ENDPOINTS" endpoint status --write-out=table
curl -fsS http://localhost:8404/stats >/dev/null
echo "Patroni healthy endpoints: $healthy; etcd quorum endpoints checked."
