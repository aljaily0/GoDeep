#!/usr/bin/env bash
# AURORA backup -> restore drill against THROWAWAY PostgreSQL containers it starts itself.
#
#   1. start a source PostgreSQL container (unique name, free random port)
#   2. apply the backend Alembic migrations, seed data incl. a real hash-chained enterprise audit log
#   3. snapshot (row counts + content md5 + sequences + audit-chain verification via backend verify_audit_chain)
#   4. pg_dump --format=custom --no-owner --no-acl   (same flags as backend/backup_database.py), time it
#   5. start a FRESH second container, pg_restore --exit-on-error --no-owner --no-acl (same flags as the backend), time it
#   6. snapshot the restored database, compare, prove the chain verifier detects tampering
#   7. ALWAYS remove both containers (and their anonymous volumes) and the temp dir
#
# It never touches any other container (aurora-test-pg, aurora-test-redis, ...). Nothing in backend/ is modified
# (PYTHONDONTWRITEBYTECODE=1). Evidence (JSON) is written to $OUT_DIR (default ha/dr-drill/evidence/<timestamp>).
#
# Usage:  ha/dr-drill/restore_drill.sh [--orgs N] [--events N] [--tasks N]
# Env:    PYTHON (default <root>/.venv/Scripts/python.exe or .venv/bin/python), PG_IMAGE (default postgres:16-alpine),
#         OUT_DIR
#
# NOT measured here: network transfer, offsite copy, WAL/PITR, Patroni failover, multi-GB data volumes.
# The timings are for the seeded data volume only; they are NOT an RTO/RPO. Targets must be set with the organization.
set -euo pipefail
export MSYS_NO_PATHCONV=1            # Git Bash on Windows: do not rewrite /tmp/... container paths

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
PG_IMAGE="${PG_IMAGE:-postgres:16-alpine}"
ORGS=3; EVENTS=2000; TASKS=200
while [ $# -gt 0 ]; do
  case "$1" in
    --orgs) ORGS="$2"; shift 2;; --events) EVENTS="$2"; shift 2;; --tasks) TASKS="$2"; shift 2;;
    *) echo "unknown argument: $1" >&2; exit 2;;
  esac
done
if [ -n "${PYTHON:-}" ]; then PY="$PYTHON"
elif [ -x "$ROOT/.venv/Scripts/python.exe" ]; then PY="$ROOT/.venv/Scripts/python.exe"
else PY="$ROOT/.venv/bin/python"; fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
UNIQ="$STAMP-$RANDOM"
SRC="aurora-drill-src-$UNIQ"
DST="aurora-drill-dst-$UNIQ"
OUT_DIR="${OUT_DIR:-$HERE/evidence/$STAMP}"
WORK="$(mktemp -d)"
mkdir -p "$OUT_DIR"
PGPASS="drill-$(date +%s)-$RANDOM"
DB=aurora_drill

# Git Bash on Windows: native Windows python needs C:/... paths, not /c/...
W() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }
now() { date +%s.%N; }
elapsed() { awk -v a="$1" -v b="$2" 'BEGIN{printf "%.2f", b-a}'; }
free_port() { "$PY" -I -c "import socket;s=socket.socket();s.bind(('127.0.0.1',0));print(s.getsockname()[1]);s.close()"; }

cleanup() {
  rc=$?
  echo "--- cleanup: removing drill containers"
  docker rm -f -v "$SRC" "$DST" >/dev/null 2>&1 || true
  rm -rf "$WORK"
  [ $rc -eq 0 ] && echo "DRILL RESULT: PASS" || echo "DRILL RESULT: FAIL (exit $rc)"
}
trap cleanup EXIT

wait_ready() {  # container name
  for _ in $(seq 1 60); do
    if docker exec "$1" pg_isready -h 127.0.0.1 -U postgres -d postgres >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  echo "container $1 did not become ready" >&2; return 1
}

start_pg() {  # name port
  docker run -d --name "$1" -p "127.0.0.1:$2:5432" -e POSTGRES_PASSWORD="$PGPASS" -e POSTGRES_DB="$3" \
    --label aurora-drill=1 "$PG_IMAGE" >/dev/null
  wait_ready "$1"
}

SRC_PORT="$(free_port)"; DST_PORT="$(free_port)"
echo "image=$PG_IMAGE src=$SRC:$SRC_PORT dst=$DST:$DST_PORT out=$OUT_DIR"

T0=$(now)
start_pg "$SRC" "$SRC_PORT" "$DB"
T1=$(now); echo "source container ready in $(elapsed "$T0" "$T1")s"

SRC_URL="postgresql+psycopg://postgres:$PGPASS@127.0.0.1:$SRC_PORT/$DB"
export PYTHONDONTWRITEBYTECODE=1

echo "--- alembic upgrade head (backend migrations, read-only use of backend/)"
M0=$(now)
( cd "$ROOT/backend" && DATABASE_URL="$SRC_URL" "$PY" -m alembic upgrade head ) >"$OUT_DIR/alembic.log" 2>&1 \
  || { tail -20 "$OUT_DIR/alembic.log"; exit 1; }
M1=$(now); echo "migrations applied in $(elapsed "$M0" "$M1")s"

echo "--- seed"
( cd "$WORK" && DATABASE_URL="$SRC_URL" PYTHONPATH="$(W "$ROOT/backend")" "$PY" "$(W "$HERE/drill_data.py")" seed \
    --orgs "$ORGS" --events "$EVENTS" --tasks "$TASKS" ) | tee "$OUT_DIR/seed.json"

echo "--- snapshot source"
( cd "$WORK" && DATABASE_URL="$SRC_URL" PYTHONPATH="$(W "$ROOT/backend")" "$PY" "$(W "$HERE/drill_data.py")" snapshot "$(W "$OUT_DIR")/snapshot-source.json" ) | tee "$OUT_DIR/snapshot-source.summary.json"

echo "--- backup (pg_dump custom format, flags as backend/backup_database.py)"
B0=$(now)
docker exec "$SRC" pg_dump -U postgres --format=custom --no-owner --no-acl --file /tmp/drill.dump --dbname "$DB"
B1=$(now)
docker exec "$SRC" pg_restore --list /tmp/drill.dump >"$WORK/toc.txt"          # archive verification, as verify_backup()
TOC=$(grep -vc '^;' "$WORK/toc.txt" || true)
docker cp "$SRC:/tmp/drill.dump" "$(W "$WORK")/drill.dump"
SIZE=$(wc -c <"$WORK/drill.dump" | tr -d ' ')
SHA=$("$PY" -I -c "import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" "$(W "$WORK")/drill.dump")
echo "backup: $SIZE bytes, toc_entries=$TOC, sha256=$SHA, took $(elapsed "$B0" "$B1")s"

echo "--- restore into a FRESH container"
R0=$(now)
start_pg "$DST" "$DST_PORT" postgres
R1=$(now)
docker exec "$DST" createdb -U postgres "$DB"
docker cp "$(W "$WORK")/drill.dump" "$DST:/tmp/drill.dump"
RS0=$(now)
docker exec "$DST" pg_restore -U postgres --exit-on-error --no-owner --no-acl --dbname "$DB" /tmp/drill.dump
RS1=$(now)
echo "fresh container ready in $(elapsed "$R0" "$R1")s; pg_restore took $(elapsed "$RS0" "$RS1")s"

DST_URL="postgresql+psycopg://postgres:$PGPASS@127.0.0.1:$DST_PORT/$DB"
echo "--- snapshot restored + verify audit chain with backend verify_audit_chain"
V0=$(now)
( cd "$WORK" && DATABASE_URL="$DST_URL" PYTHONPATH="$(W "$ROOT/backend")" "$PY" "$(W "$HERE/drill_data.py")" snapshot "$(W "$OUT_DIR")/snapshot-restored.json" ) | tee "$OUT_DIR/snapshot-restored.summary.json"
V1=$(now)
( cd "$WORK" && "$PY" -I "$(W "$HERE/drill_data.py")" compare "$(W "$OUT_DIR")/snapshot-source.json" "$(W "$OUT_DIR")/snapshot-restored.json" ) 2>&1 | tee "$OUT_DIR/compare.txt" || true
grep -q '^COMPARE OK' "$OUT_DIR/compare.txt"

echo "--- negative control: verifier must detect tampering on the restored database (rolled back)"
( cd "$WORK" && DATABASE_URL="$DST_URL" PYTHONPATH="$(W "$ROOT/backend")" "$PY" "$(W "$HERE/drill_data.py")" tamper ) | tee "$OUT_DIR/tamper-check.json"

cat >"$OUT_DIR/timings.json" <<EOF
{
  "image": "$PG_IMAGE",
  "seed": {"orgs": $ORGS, "audit_events_per_org": $EVENTS, "tasks_per_org": $TASKS},
  "backup_seconds": $(elapsed "$B0" "$B1"),
  "backup_bytes": $SIZE,
  "backup_toc_entries": $TOC,
  "backup_sha256": "$SHA",
  "fresh_container_ready_seconds": $(elapsed "$R0" "$R1"),
  "pg_restore_seconds": $(elapsed "$RS0" "$RS1"),
  "snapshot_and_verify_seconds": $(elapsed "$V0" "$V1"),
  "note": "Seeded-volume timings on a developer workstation. NOT an RTO/RPO; targets must be set with the organization."
}
EOF
cat "$OUT_DIR/timings.json"
