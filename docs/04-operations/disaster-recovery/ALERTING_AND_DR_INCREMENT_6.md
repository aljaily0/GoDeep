# Alerting and DR - Increment 6

Date: 2026-12-15. Scope: `observability/`, `scripts/dr/`, `docs/operations/`, root compose files. Nothing under `backend/`, `aurora/`, `frontend/`, `ha/` was edited; no git operation was performed; no stack was started.

## 1. Changes
| Area | Change |
|---|---|
| Alert rules | New `observability/prometheus/rules/aurora-domain-alerts.yml`, 17 alerts, all on metrics that exist in `backend/app/metrics.py`: outbox backlog growing (>100 and positive 15m delta), oldest unpublished age (>5m warning, >30m critical), dead-lettered >0, poison / transient publish failures, relay loop failures, relay last-success stale (>5m, critical), relay metrics absent, DB-gauges scrape failing, tenant kill switch active (info) and active 24h (warning), global kill switch (critical), RLS check not ok (critical), agent failure ratio >20% (min 10 executions in 15m), problem-response spike by `code` (>1/s, noise codes excluded) and 500/503 problem responses. Every alert has `summary`, `description`, `runbook_url` (repo-relative path, no docs site URL is known). The existing rules use `runbook:`; the new file uses `runbook_url` as requested. DB-derived gauges are aggregated with `max()` because every API replica reports the same cluster-wide value. |
| Alert tests | New `observability/prometheus/tests/aurora-domain-alerts-tests.yml` (two small test groups: firing with full label/annotation match, and a healthy-quiet group). The old burn-rate test file was not touched. |
| Worker scrape | `AURORA_WORKER_METRICS_PORT: "9201"` on `distributed-worker` in `docker-compose.yml` and `docker-compose.app-ha.yml` (`docker-compose.ha.yml` has no worker). No `ports:`/`expose` added: not published to the host. New job `aurora-relay` -> `distributed-worker:9201` in `observability/prometheus.yml` and `prometheus-ha.yml`. A static target scrapes one replica only; scaled workers need `dns_sd_configs` (comment in the files). |
| Dashboards | `aurora-outbox-relay.json` and `aurora-agent-kernel.json` (version 2): new rows with stat/timeseries panels for the outbox gauges and relay counters, DB scrape ok, global/tenant kill switch, RLS check and problem classes, executions by status/code, failure ratio, duration p50/p95/p99, kill-switch changes, problem responses by code. Datasources use `${ds}`; panel ids unique; the "cannot show" text panels were rewritten. |
| DR | `scripts/dr/backup_ha.sh`: documents that `DATABASE_URL` must be the `aurora_backup` role, strips a `+psycopg` driver suffix, and (if `psql` exists) refuses to dump (exit 3) unless the role is superuser/BYPASSRLS (`SKIP_ROLE_CHECK=YES` to skip). `scripts/dr/restore_dump.sh`: final message now reminds to re-run `backend/db/provision_app_role.sql`. No other `scripts/dr` script runs `pg_dump`. `docs/04-operations/runbooks/runbook-database-restore.md`: HA backup role documented (replaces the "unverified" note), restore must use the owner not `aurora_backup`, `provision_app_role.sql` reminder kept and extended. |

## 2. Validation (commands and exact results)
Scratchpad: `C:\Users\hme2\AppData\Local\Temp\claude\s\755759714758\scratchpad\`. Image `mirror.gcr.io/prom/prometheus:v2.55.1`, `MSYS_NO_PATHCONV=1`, `--entrypoint promtool`, read-only mounts.
- `promtool check rules aurora-domain-alerts.yml`: `SUCCESS: 17 rules found`.
- `promtool test rules aurora-domain-alerts-tests.yml`: `SUCCESS` (about 22 s wall time). Negative check in the scratchpad (one expected annotation changed from 2 to 3): promtool reported `FAILED` for `AuroraOutboxDeadLettered`, so the tests are not vacuous.
- `promtool check config` for `prometheus.yml` and `prometheus-ha.yml` (in the scratchpad repo copy, rules mounted at `/etc/prometheus/rules`): both `valid prometheus config file syntax`, 4 rule files found; rules `17 + 10 + 24 + 84` all SUCCESS.
- Python `json.load` of both dashboards: valid; unique panel ids (agent kernel 20 panels, outbox relay 17); no overlapping `gridPos`; datasource uids only `${ds}` / `${loki}`.
- `docker compose -f <file> --env-file .env config -q` in the scratchpad repo copy with placeholder env files (`backend/.env`, `.env`, `.env.ha`; no real secrets): `docker-compose.yml` rc=0, `docker-compose.app-ha.yml` rc=0, `docker-compose.ha.yml` rc=0. `config` output shows `AURORA_WORKER_METRICS_PORT: "9201"` for the worker in both changed files and no `ports` key on the worker.
- `bash -n scripts/dr/backup_ha.sh` and `bash -n scripts/dr/restore_dump.sh`: both OK.
- Restore drill (section 3).

## 3. Restore drill with an `aurora_backup`-equivalent role
Script: `restore_drill.sh` copied to `...\scratchpad\restore_drill_backuprole.sh` and adapted there (`ha/` not edited; evidence written to `...\scratchpad\drill-evidence\`). Changes: before the dump it creates `aurora_backup` with the same attributes as `ha/postgres/provision_ha_roles.sql` (LOGIN, NOSUPERUSER, BYPASSRLS, NOCREATEDB/NOCREATEROLE/NOREPLICATION, connection limit 3, `pg_read_all_data`, `default_transaction_read_only=on`) and a negative-control role `aurora_nobypass` (NOBYPASSRLS); the dump is taken as `aurora_backup` over TCP with a password; after restore `backend/db/provision_app_role.sql` is run. Command: `PG_IMAGE=postgres:16-alpine bash restore_drill_backuprole.sh --orgs 2 --events 300 --tasks 50`. Result `DRILL RESULT: PASS`:
- negative control: `pg_dump` as `aurora_nobypass` failed: `query would be affected by row-level security policy for table "enterprise_approvals"`.
- `CREATE TABLE` as `aurora_backup`: `cannot execute CREATE TABLE in a read-only transaction`.
- dump as `aurora_backup`: 203995 bytes, 392 TOC entries, sha256 `df34b209aaee2c1cd27ceba3fb928b55545f97693a1bfef6cbcd52852abab379`, 19.69 s.
- fresh container, `pg_restore --exit-on-error --no-owner --no-acl` as postgres: 101.63 s (fresh container ready in 77.63 s; slow host).
- `provision_app_role.sql` on the restored DB: rc OK, `aurora_app | rolsuper f | rolbypassrls f`.
- snapshot compare: `COMPARE OK: row counts, content md5, sequences and audit chains identical` (40 tables, 856 rows, audit chains of orgs 1 and 2 valid).
- tamper negative control: verifier detected tampering (`valid: false`, first invalid seq 6) and was rolled back.
- Containers `aurora-drill-src-*` / `aurora-drill-dst-*` removed (0 left). `aurora-test-pg`, `aurora-test-redis` untouched.
Timings are for this tiny seeded volume on a slow host, not an RTO/RPO.

## 4. Unverified / not done
- No live Prometheus scrape, Alertmanager routing or notification was run; alerts were only unit-tested with synthetic series. Alertmanager's only receiver is still `null` (see HA increment 5), so nothing pages anyone.
- The `aurora-relay` scrape job and `AURORA_WORKER_METRICS_PORT` were validated only syntactically (`promtool check config`, `compose config`); no worker was started, so that the worker actually serves `/metrics` on 9201 and Prometheus reaches it is unverified. Until it is up, `AuroraOutboxRelayMetricsAbsent` fires (by design), and `AuroraOutboxRelayStale` has no data.
- Relay and agent counters are process-local; with several API processes per scrape target or several workers the series reflect only the scraped process. Not assessed.
- Metric thresholds (100 events, 5m/30m, 20%, 1/s) are proposals, not tuned against real traffic. `AuroraProblemResponseSpike` uses a fixed noise-code exclusion list.
- The `http_500`/`http_503` codes in `AuroraServerErrorProblemResponses` come from the `problem_code_label` fallback for responses without a code; not observed live.
- Dashboards: valid JSON only; not loaded into Grafana.
- `scripts/dr/backup_ha.sh` role pre-check was only syntax-checked (`bash -n`), not executed against a database. The drill used the equivalent role created by hand, not the real `ha-db-provision` service, HAProxy or Patroni.
- The compose `backup` service passes a `postgresql+psycopg://` URL to `scheduled_backup.py` (backend, not changed); whether its `pg_dump` call accepts that form was not checked.
- The old `slo-burn-tests.yml` was not run or fixed.
- An empty directory `observability/sedF7mSkx` (stray temp dir, empty, pre-existing at the start of this task) was left in place.
