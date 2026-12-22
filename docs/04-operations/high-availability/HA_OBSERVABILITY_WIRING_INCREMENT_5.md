# HA / observability wiring - Increment 5

Date: 2026-12-15. Scope: root compose files, `.env.example`, `.env.ha.example`, `ha/`, `observability/`. Nothing under `backend/`, `aurora/`, `frontend/` was edited. **No full stack was started and no failover of Patroni/etcd was exercised**; only throwaway containers (names `a5-*`, all removed) were used for the checks below.

## 1. Gaps reported earlier, verified, and what was done

| # | Gap (verified) | Change |
|---|---|---|
| 1 | `rule_files: /etc/prometheus/rules/*.yml` present in both prometheus configs, directory not mounted. Confirmed. | `./observability/prometheus/rules:/etc/prometheus/rules:ro` added to `prometheus` in `docker-compose.yml` and `docker-compose.app-ha.yml` (the only two files that run Prometheus). `observability/prometheus/tests` is not mounted. |
| 2 | `ha/haproxy/haproxy.cfg` and `ha/redis/sentinel.conf` missing. Confirmed. | Both created (section 3, 4). |
| 3 | No Alertmanager. Confirmed. | `alertmanager` service in `docker-compose.yml` and `docker-compose.app-ha.yml` (`prom/alertmanager:v0.28.1`, UI on `127.0.0.1:9093`, volume `alertmanager_data`), `observability/alertmanager/alertmanager.yml`, `alerting:` block in `prometheus.yml` and `prometheus-ha.yml`. **The only receiver is `null`: nobody is notified.** A commented placeholder shows where a real receiver goes (secrets via `url_file`, not in the file). The `notify=page|ticket` labels of the rules are not routed anywhere yet. |
| 4 | No Postgres/Patroni/HAProxy/Redis telemetry in HA. Confirmed. | See section 5. |
| 5 | `pg_dump` fails for a role that is neither superuser nor BYPASSRLS; Patroni `aurora` has login/createrole/createdb. Confirmed by experiment (section 6). | Dedicated read-only `aurora_backup` role (BYPASSRLS), created by a one-shot service; HA `backup` service switched to it. App role untouched. |

## 2. Files

Created: `ha/haproxy/haproxy.cfg`, `ha/redis/sentinel.conf`, `ha/postgres/provision_ha_roles.sql`, `ha/postgres/provision-roles.sh`, `observability/alertmanager/alertmanager.yml`, this document.
Modified: `docker-compose.yml`, `docker-compose.ha.yml`, `docker-compose.app-ha.yml`, `.env.example`, `.env.ha.example`, `observability/prometheus.yml`, `observability/prometheus-ha.yml`.

## 3. HAProxy (`ha/haproxy/haproxy.cfg`)
- `postgres_write` (`:5432`): TCP, health check `GET /primary` on port 8008 of each Patroni node, expect 200 (leader only). `postgres_read` (`:5433`): `GET /replica`, round robin; port 5433 is reachable on the `aurora-ha` network but **not published**; the app uses 5432 only.
- `on-marked-down shutdown-sessions`: sessions to a demoted leader are dropped at once. Docker DNS resolver + `init-addr libc,none` so a node that is not up yet (or is recreated with a new IP) does not stop HAProxy from starting.
- `frontend prometheus` on `:8404`: built-in exporter, **only `GET /metrics`**, everything else 404. No stats UI and no admin interface (deliberate: nothing to protect with a password file). Compose publishes it to `127.0.0.1` only; inside `aurora-ha` any container can read the metrics (no secrets, no control).
- Image pinned `haproxy:3.0.32-alpine` (was `3.0-alpine`); that patch version is the one the config was checked with.

## 4. Redis Sentinel (`ha/redis/sentinel.conf`) and a compose fix
- Monitors `aurora-redis` at `redis-primary:6379`, **quorum 2 of 3 Sentinels**, `down-after-milliseconds 5000`, `failover-timeout 60000`, `parallel-syncs 1`. Password: the existing compose entrypoint appends `sentinel auth-pass aurora-redis $REDIS_PASSWORD` from `.env.ha`; the file contains no secret.
- **Writable config**: Sentinel rewrites its own config at runtime. The template is mounted read-only; the existing entrypoint copies it to `/data/sentinel.conf` (named volume) on first start and runs Sentinel on the copy (observed in the test: the copy got `myid`, known sentinels, epochs). Sentinels 2/3 use `sed 's/26379/<port>/'`, which replaces the first `26379` per line, so `26379` appears only on the `port` line. Consequence: later template edits or a `REDIS_PASSWORD` rotation do not reach an existing copy; delete the `redis_sentinelN_data` volume or edit `/data/sentinel.conf`.
- `protected-mode no`: required, otherwise Sentinel refuses non-loopback clients (other Sentinels, the apps). Sentinels are not published to the host. No Sentinel password (the compose healthchecks and the app compose files pass none); anyone on `aurora-ha` can talk to Sentinel. Follow-up: `requirepass` + `REDIS_SENTINEL_PASSWORD` in the app compose.
- `sentinel announce-hostnames yes` + `resolve-hostnames yes`: tested; without announce-hostnames Sentinel rewrote the monitor line to the container IP (stale after the container is recreated), with it the hostname is kept.
- **Defect fixed in `docker-compose.ha.yml`**: `redis-primary` had no `--masterauth`. After a failover Sentinel turns the old primary into a replica of a password-protected master; without `masterauth` it could never resync. Added `--masterauth "$$REDIS_PASSWORD"`.

## 5. Telemetry wiring
In `docker-compose.ha.yml` (network `aurora-ha`, which `prometheus` of `docker-compose.app-ha.yml` already joins): `postgres-exporter1..3` (`quay.io/prometheuscommunity/postgres-exporter:v0.16.0@sha256:6999a765...2bb0`, one per Patroni node), `redis-exporter` (`oliver006/redis_exporter:v1.67.0@sha256:120f7ec7...a9e7`, multi-target), `ha-db-provision` (below). Digests were taken from a pull from quay.io (origin); the same digests came back through `mirror.gcr.io`. Alertmanager is tagged only (`v0.28.1`), the digest `sha256:27c475db...15ba` (seen via the mirror) is not pinned because it was not verified against Docker Hub.

`observability/prometheus-ha.yml` jobs added: `patroni` (`patroni{1,2,3}:8008/metrics`), `postgres` (3 exporters), `haproxy` (`haproxy:8404/metrics`), `redis` (exporter in `/scrape` mode with relabeling over `redis-primary`, `redis-replica1`, `redis-replica2`; job name `redis` so `AuroraRedisDown` and `AuroraRedisMemoryHigh` now apply in HA; `redis_instance_info{role}` identifies the current master).

Monitoring role `aurora_monitor`: `pg_monitor` only, NOSUPERUSER, NOBYPASSRLS, connection limit 5; verified it cannot read an application table (`permission denied`). The outbox / kill-switch custom queries suggested in `required-instrumentation.md` (they need RLS bypass) are NOT added: that remains a conscious decision for the owner.

Credentials: compose interpolation (`${AURORA_MONITOR_DB_PASSWORD:?}`, `${REDIS_PASSWORD:?}`, `${PATRONI_SUPERUSER_PASSWORD:?}`) instead of `env_file`, so the exporters do not receive every secret of `.env.ha`. These values must therefore also be in the root `.env` (the repository's existing convention; `.env.example` / `.env.ha.example` updated).

## 6. Backup role (gap 5)
Reproduced on a throwaway `postgres:16`: owner role created like Patroni's `aurora` (login/createrole/createdb), table with `FORCE ROW LEVEL SECURITY`. `pg_dump --format=custom --no-owner --no-acl` as that role failed: `query would be affected by row-level security policy for table "t"`, rc=1.

Fix: `ha/postgres/provision_ha_roles.sql` (idempotent, passwords via `\getenv`, not on argv) run by the one-shot `ha-db-provision` (image built from `./ha/patroni` for psql 16; connects through HAProxy as `postgres`; waits up to ~3 min for a writable primary). It creates `aurora_backup`: LOGIN, `BYPASSRLS`, member of `pg_read_all_data`, NOSUPERUSER/NOCREATEDB/NOCREATEROLE/NOREPLICATION, connection limit 3, `default_transaction_read_only=on`. A one-shot service is used because `bootstrap.users` in the Patroni files runs only on a new cluster, and `backend/` SQL was off limits. `docker-compose.app-ha.yml` `backup` now connects as `${AURORA_BACKUP_DB_USER:-aurora_backup}` / `${AURORA_BACKUP_DB_PASSWORD:?}`. The RLS role split is unchanged: `aurora_app` stays NOBYPASSRLS; `aurora` (owner for migrations) is not given BYPASSRLS.
Trade-off: `aurora_backup` can read all data in the cluster; keep its password only in the backup service environment. `scripts/dr/backup_ha.sh` takes `DATABASE_URL` from the caller: use the `aurora_backup` URL there too (not changed, outside scope). `docs/04-operations/runbooks/runbook-database-restore.md` still says the HA backup role is unverified; it should be updated by its owner.

**Operational impact**: existing HA deployments must add `AURORA_MONITOR_DB_PASSWORD`, `AURORA_BACKUP_DB_PASSWORD` (and optionally `AURORA_BACKUP_DB_USER`) to the root `.env` / `.env.ha`, start `ha-db-provision` once (`docker compose -f docker-compose.ha.yml up ha-db-provision`) before the app stack's `backup` service can log in. `docker-compose.app-ha.yml` fails fast at `config` time when `AURORA_BACKUP_DB_PASSWORD` is missing.

## 7. Validation (exact commands and results)
Compose files were validated in a copy of the repo in the scratchpad (`C:\Users\hme2\AppData\Local\Temp\claude\s\755759714758\scratchpad\repo\`) because `backend/.env`, `.env`, `.env.ha` do not exist in the repo and `backend/` must not be touched; the copy had an empty `backend/.env`, `.env.ha` = `.env.ha.example`, and `.env` assembled from both examples (placeholders only, no real secrets), passed with `--env-file .env`.
- `docker compose -f docker-compose.yml --env-file .env config -q` rc=0; `-f docker-compose.app-ha.yml` rc=0; `-f docker-compose.ha.yml` rc=0. Negative: ha file without env -> `required variable AURORA_MONITOR_DB_PASSWORD is missing a value`.
- `promtool check config` (image `mirror.gcr.io/prom/prometheus:v2.55.1`, config and rules mounted read-only) for `prometheus.yml` and `prometheus-ha.yml`: both `SUCCESS ... valid prometheus config file syntax`, 3 rule files found (10 + 24 + 84 rules). `promtool check rules` on the three rule files: SUCCESS (10, 24, 84).
- `amtool check-config` (`mirror.gcr.io/prom/alertmanager:v0.28.1`): `SUCCESS`, 1 receiver, 0 inhibit rules.
- `haproxy -c -f` (`haproxy:3.0.32-alpine`): rc=0 (NOTICE lines "could not resolve address 'patroniN', disabling server" appear only because Docker DNS does not exist in the check container).
- Sentinel, throwaway network, compose-identical entrypoints, dummy password: 3 Sentinels + master `redis-primary` + 2 replicas. `sentinel master aurora-redis`: `ip redis-primary`, `flags master`, `num-slaves 2`, `num-other-sentinels 2`, `quorum 2`; `sentinel ckquorum`: `OK 3 usable Sentinels`. Stopped the master: Sentinel promoted a replica (`get-master-addr-by-name` returned the replica IP); restarted the old master: `role:slave`, `master_link_status:up` (this used `--masterauth`). Final LF-normalised `sentinel.conf` re-checked with 2 Sentinels: `flags master`, `quorum 2`, no config errors. This was Redis failover in a throwaway setup, not in the real compose stack.
- redis_exporter v1.67.0 `/scrape?target=redis://<node>:6379` against the 3 nodes (password): `redis_up 1` each. Pointing it at a Sentinel gives `redis_up 0` (not supported).
- Roles (throwaway `postgres:16-bookworm`): provisioning script run twice (idempotent), rc=0, resulting roles `aurora_backup` (super f, bypassrls t, limit 3), `aurora_monitor` (super f, bypassrls f, limit 5). `pg_dump` as `aurora_backup` rc=0 (1 table, 2 rows in the dump); `INSERT` as `aurora_backup`: `cannot execute INSERT in a read-only transaction`; `SELECT` on the table as `aurora_monitor`: `permission denied`; `postgres_exporter` v0.16.0 with `DATA_SOURCE_URI/USER/PASS` as `aurora_monitor`: `pg_up 1`. Missing password: wrapper exits 2.
- Found while testing: psql 16 ignores the exit status of `\quit 3`, so `provision-roles.sh` checks the variables itself (same pattern exists in `backend/db/provision_app_role.sql`, not changed).
- Housekeeping: files rewritten by a Windows Python script had become CRLF; converted back to LF (originals were LF), `git diff --stat` is now small and line-ending clean. All `a5-*` containers and networks removed; `aurora-test-pg` and `aurora-test-redis` untouched.

## 8. Not verified / open
- No stack was started: Patroni `/metrics`, the HAProxy `/metrics` endpoint, the Docker-DNS behaviour of HAProxy, `ha-db-provision` inside compose (build of `ha/patroni`, `depends_on`, the exact Patroni leader routing), exporter-to-Patroni-node connections (pg_hba allows them, not run) and Prometheus actually scraping/alerting are unverified. Patroni failover, etcd loss, HAProxy re-routing and the app's reconnection are unexercised.
- Alertmanager delivers nothing until a real receiver is configured and tested.
- No Sentinel metrics (the exporter cannot scrape Sentinel); master change is visible through `redis_instance_info{role}` only. No new alert rules were added (Patroni/Postgres/HAProxy alerts, `time()-backup` etc. are follow-ups; rule files were not changed).
- Sentinel has no password; sentinel config copy is not refreshed on password rotation (section 4).
- `backup` in `docker-compose.app-ha.yml` needs the role from the HA project; this cross-project dependency is documented, not enforced.
- Backup restore with a dump taken by `aurora_backup` was not re-drilled (`pg_dump` succeeded; restore path unchanged: `--no-owner --no-acl`).
- Outbox/kill-switch DB metrics via postgres_exporter custom queries are not configured.
