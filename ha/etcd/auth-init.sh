#!/bin/sh
# One-shot, idempotent etcd authentication bootstrap (V6-08). The etcd image has no shell, so this runs in the
# Patroni image (curl) and talks to etcd's v3 JSON gateway (/v3/auth/...). Secrets come ONLY from the environment:
#   ETCD_ROOT_PASSWORD         password of the etcd "root" user (administration, held only by this job)
#   PATRONI_ETCD3_USERNAME     the Patroni account (default "patroni")
#   PATRONI_ETCD3_PASSWORD     its password; the account may only read/write keys under /service/
#   ETCD_URLS                  comma separated client URLs (default https://etcd1:2379,https://etcd2:2379,https://etcd3:2379)
#   ETCD_CACERT                CA bundle that signed the etcd server certificates (required: etcd serves TLS only)
#   ETCD_CERT / ETCD_KEY       client certificate + key (etcd runs with --client-cert-auth, so they are required)
# Re-running syncs passwords (rotation) and permissions. Transport is TLS (client + peer, docs/04-operations/high-availability/HA_TLS.md);
# password auth on top limits which etcd account may touch which keys. There is NO plaintext fallback: if the TLS
# material is missing or wrong the job fails.
set -eu
: "${ETCD_ROOT_PASSWORD:?ETCD_ROOT_PASSWORD is required}"
: "${PATRONI_ETCD3_PASSWORD:?PATRONI_ETCD3_PASSWORD is required}"
PUSER="${PATRONI_ETCD3_USERNAME:-patroni}"
URLS="${ETCD_URLS:-https://etcd1:2379,https://etcd2:2379,https://etcd3:2379}"
: "${ETCD_CACERT:?ETCD_CACERT is required (etcd is TLS only)}"
: "${ETCD_CERT:?ETCD_CERT is required (etcd requires client certificates)}"
: "${ETCD_KEY:?ETCD_KEY is required (etcd requires client certificates)}"
case "$ETCD_ROOT_PASSWORD$PATRONI_ETCD3_PASSWORD$PUSER" in
  *\"*|*\\*) echo "etcd credentials must not contain quotes or backslashes (use URL-safe hex)" >&2; exit 2 ;;
esac
[ "$ETCD_ROOT_PASSWORD" != "$PATRONI_ETCD3_PASSWORD" ] || { echo "root and patroni passwords must differ" >&2; exit 2; }
BASE=${URLS%%,*}
case "$BASE" in https://*) ;; *) echo "ETCD_URLS must be https:// (etcd is TLS only)" >&2; exit 2 ;; esac
# every request goes through this wrapper: server verification + client certificate
tcurl() { curl --cacert "$ETCD_CACERT" --cert "$ETCD_CERT" --key "$ETCD_KEY" "$@"; }
TOKEN=""
out=/tmp/etcd-auth-resp.$$
trap 'rm -f "$out"' EXIT

# Token handling: every auth mutation (and a password change) invalidates outstanding simple tokens, so once auth is
# on we log in again before each call.
login() {
  CODE=$(tcurl -sS -o "$out" -w '%{http_code}' -d "{\"name\":\"root\",\"password\":\"$ETCD_ROOT_PASSWORD\"}" \
    "$BASE/v3/auth/authenticate" || echo 000)
  TOKEN=$(sed -n 's/.*"token"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$out")
}

# call <path> <json> : sets CODE; body in $out. Uses a fresh root token once authentication is enabled.
call() {
  if [ "${ENABLED:-0}" = 1 ]; then login; fi
  if [ -n "$TOKEN" ]; then
    CODE=$(tcurl -sS -o "$out" -w '%{http_code}' -H "Authorization: $TOKEN" -d "$2" "$BASE$1" || echo 000)
  else
    CODE=$(tcurl -sS -o "$out" -w '%{http_code}' -d "$2" "$BASE$1" || echo 000)
  fi
}
# must <path> <json> [ok-substring] : success on 2xx, or when the body contains the tolerated substring.
must() {
  call "$1" "$2"
  case "$CODE" in 2??) return 0 ;; esac
  if [ -n "${3:-}" ] && grep -q "$3" "$out"; then return 0; fi
  echo "etcd call $1 failed (HTTP $CODE): $(head -c 200 "$out")" >&2
  exit 1
}

# wait until the cluster answers
i=0
until tcurl -sS -o /dev/null -f "$BASE/health" 2>/dev/null; do
  i=$((i + 1)); [ "$i" -lt 60 ] || { echo "etcd not reachable at $BASE" >&2; exit 1; }
  sleep 2
done

b64() { printf '%s' "$1" | base64 | tr -d '\n'; }

# Is authentication already enabled? (authenticate as root works only then)
ENABLED=0
login
if [ "$CODE" = 200 ] && [ -n "$TOKEN" ]; then
  ENABLED=1
elif grep -q 'not enabled' "$out"; then
  ENABLED=0
else
  echo "cannot authenticate as etcd root (wrong ETCD_ROOT_PASSWORD?): $(head -c 200 "$out")" >&2
  exit 1
fi

if [ "$ENABLED" = 0 ]; then
  must /v3/auth/user/add "{\"name\":\"root\",\"password\":\"$ETCD_ROOT_PASSWORD\"}" 'already exists'
  must /v3/auth/role/add '{"name":"root"}' 'already exists'
  must /v3/auth/user/grant '{"user":"root","role":"root"}'
fi
# (when auth is already on, the root password was just proven correct by the login above: nothing to change)

# Patroni: read/write ONLY below /service/ (its namespace); range_end "/service0" = prefix end of "/service/".
must /v3/auth/role/add '{"name":"patroni_rw"}' 'already exists'
must /v3/auth/role/grant "{\"name\":\"patroni_rw\",\"perm\":{\"permType\":\"READWRITE\",\"key\":\"$(b64 /service/)\",\"range_end\":\"$(b64 /service0)\"}}"
must /v3/auth/user/add "{\"name\":\"$PUSER\",\"password\":\"$PATRONI_ETCD3_PASSWORD\"}" 'already exists'
must /v3/auth/user/changepw "{\"name\":\"$PUSER\",\"password\":\"$PATRONI_ETCD3_PASSWORD\"}"
must /v3/auth/user/grant "{\"user\":\"$PUSER\",\"role\":\"patroni_rw\"}"

if [ "$ENABLED" = 0 ]; then
  must /v3/auth/enable '{}'
fi
echo "etcd authentication enabled; accounts: root, $PUSER (prefix /service/)"
