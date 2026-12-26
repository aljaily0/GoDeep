#!/usr/bin/env bash
# DEV / TEST ONLY: private CA + one certificate per HA service for docker-compose.ha.yml.
# Production certificates come from the organisation's PKI / Vault (docs/04-operations/high-availability/HA_TLS.md), not from this script.
#
#   bash ha/tls/gen-dev-certs.sh              create the CA and any missing service certificate (idempotent)
#   bash ha/tls/gen-dev-certs.sh --renew      re-issue every service certificate with the existing CA (rotation)
#   bash ha/tls/gen-dev-certs.sh --new-ca     destroy the CA and everything and start over (all services must restart)
#
# Output (git-ignored, see ha/tls/.gitignore): ${TLS_OUT:-ha/tls/certs}/
#   ca.crt                      public CA certificate: the only file clients (backend, Prometheus, ...) need
#   ca/ca.key                   CA private key: keep OFF the cluster, never mounted into a container
#   <service>/tls.crt tls.key ca.crt   one directory per service; mount ONLY that directory into that service
#   haproxy/haproxy.pem         HAProxy client certificate + key in one PEM (for health checks)
# No "-subj /CN=..." arguments are used (Git Bash would rewrite them); everything goes through config files.
# Env: DAYS_LEAF (825) DAYS_CA (3650) KEY_MODE (0644: containers run as different uids, dev only; use 0600/0640 and
# matching ownership where the platform supports it).
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
OUT="${TLS_OUT:-$here/certs}"
DAYS_LEAF="${DAYS_LEAF:-825}"
DAYS_CA="${DAYS_CA:-3650}"
KEY_MODE="${KEY_MODE:-0644}"
MODE=create
case "${1:-}" in
  "") ;; --renew) MODE=renew ;; --new-ca) MODE=newca ;;
  *) echo "usage: $0 [--renew|--new-ca]" >&2; exit 2 ;;
esac
command -v openssl >/dev/null || { echo "openssl is required" >&2; exit 2; }

# service-name|extra DNS SANs (comma separated)|usage (server: serverAuth+clientAuth, client: clientAuth only)
# Every certificate also gets DNS:localhost and IP:127.0.0.1 (healthchecks run against 127.0.0.1 inside the container).
SERVICES='
etcd1||server
etcd2||server
etcd3||server
etcd-auth-init||client
patroni1|haproxy|server
patroni2|haproxy|server
patroni3|haproxy|server
haproxy||client
redis-primary||server
redis-replica1||server
redis-replica2||server
redis-sentinel1||server
redis-sentinel2||server
redis-sentinel3||server
redis-exporter||client
'

if [ "$MODE" = newca ]; then rm -rf "$OUT"; fi
mkdir -p "$OUT/ca"
umask 077

if [ ! -f "$OUT/ca/ca.key" ] || [ ! -f "$OUT/ca.crt" ]; then
  openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$OUT/ca/ca.key"
  cfg="$(mktemp)"
  cat >"$cfg" <<EOC
[req]
distinguished_name = dn
x509_extensions = ext
prompt = no
[dn]
O = Aurora DEV
CN = Aurora HA DEV CA (not for production)
[ext]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
EOC
  openssl req -x509 -new -key "$OUT/ca/ca.key" -sha256 -days "$DAYS_CA" -config "$cfg" -out "$OUT/ca.crt"
  rm -f "$cfg"
  chmod 0644 "$OUT/ca.crt"
  echo "created CA $OUT/ca.crt"
fi

issue() { # name extra-sans usage
  local name="$1" extra="$2" usage="$3" dir="$OUT/$1" cfg eku san n=1
  if [ -f "$dir/tls.crt" ] && [ "$MODE" = create ]; then echo "keep   $name"; return; fi
  mkdir -p "$dir"
  case "$usage" in server) eku="serverAuth,clientAuth" ;; client) eku="clientAuth" ;; esac
  san="DNS.1 = $name
DNS.2 = localhost
IP.1 = 127.0.0.1"
  n=3
  if [ -n "$extra" ]; then
    local IFS=,
    for d in $extra; do san="$san
DNS.$n = $d"; n=$((n + 1)); done
  fi
  # etcd (3.5) rejects EVERY request that reaches its gRPC gateway (/v3 JSON, used by Patroni's etcd3 client and by
  # etcd-auth-init) with "CommonName of client sending a request against gateway will be ignored" once authentication
  # is enabled, when the client certificate carries a CommonName. Certificates of etcd clients therefore have NO CN
  # (identity comes from the etcd user/password; DNS SANs are what the servers verify).
  case "$name" in etcd-auth-init|patroni*) cn_line="" ;; *) cn_line="CN = $name" ;; esac
  cfg="$(mktemp)"
  cat >"$cfg" <<EOC
[req]
distinguished_name = dn
prompt = no
[dn]
O = Aurora DEV
$cn_line
[ext]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = $eku
subjectAltName = @san
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
[san]
$san
EOC
  openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$dir/tls.key"
  openssl req -new -key "$dir/tls.key" -config "$cfg" -out "$dir/tls.csr"
  openssl x509 -req -in "$dir/tls.csr" -CA "$OUT/ca.crt" -CAkey "$OUT/ca/ca.key" -CAcreateserial \
    -CAserial "$OUT/ca/ca.srl" -days "$DAYS_LEAF" -sha256 -extfile "$cfg" -extensions ext -out "$dir/tls.crt" 2>/dev/null
  rm -f "$cfg" "$dir/tls.csr"
  cp "$OUT/ca.crt" "$dir/ca.crt"
  if [ "$name" = haproxy ]; then cat "$dir/tls.crt" "$dir/tls.key" >"$dir/haproxy.pem"; chmod "$KEY_MODE" "$dir/haproxy.pem"; fi
  chmod "$KEY_MODE" "$dir/tls.key"; chmod 0644 "$dir/tls.crt" "$dir/ca.crt"
  echo "issued $name"
}

printf '%s\n' "$SERVICES" | while IFS='|' read -r name extra usage; do
  [ -n "$name" ] && issue "$name" "$extra" "$usage"
done
echo "done: $OUT (git-ignored; never commit it)"
