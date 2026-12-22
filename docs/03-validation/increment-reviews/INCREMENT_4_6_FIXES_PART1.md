# Increment 4-6 review fixes, part 1 (aurora / ha / observability / scripts/dr / compose / env examples)

Scope: findings of `INCREMENT_4_6_REVIEW.md` whose fix lives only in `aurora/`, `ha/`, `observability/`, `scripts/dr/`, `docs/operations/`, the root compose files and the `.env*.example` files. Nothing under `backend/` or `frontend/` and no git state was touched. Base: commit `5d128a7`.

Host notes: Docker Hub returns 403, so throwaway probes used `mirror.gcr.io/...` images (and the already-pulled `quay.io/coreos/etcd:v3.5.17`); image references in the repo were not changed. Every container/network started for probes was removed (`aurora-test-pg`, `aurora-test-redis` and other existing containers were not touched).

## Status table

| Id | Status | Summary |
|---|---|---|
| V6-03 | fixed (one residual, see below) | audit-chain alerts + tests, stale comments fixed, integrity jobs on by default in compose |
| V6-04 | fixed | `pg_read_all_data` replaced by narrow SELECT grants; probe proves dump works and `pg_authid` is denied |
| V6-08 | partially fixed | Patroni REST auth, etcd auth, Sentinel auth added; TLS / etcd peer auth / unpublishing control ports not done |
| V6-09 | fixed | scanner reworked, tests for every missed shape and for benign lines |
| V6-10 | fixed | baseline verifier only allows rc 1 |
| V6-16 | fixed (compose part) | API port published on loopback by default |
| V6-17 | partially fixed | NUL check fixed, comma in workspace path refused; unbounded workspace disk not addressed |
| V6-18 | partially fixed (ha part fixed) | `ha/postgres` no longer sends plaintext passwords in statement text; `backend/db` part is a backend follow-up |
| V6-24 | not changed | least-privilege `env_file` split, `sslmode=disable` exporters, `pg_hba 0.0.0.0/0` left as is (see notes) |
| V6-01, -02, -05, -06, -07, -11, -12, -13, -14, -15, -19, -20, -21, -22, -23 | follow-up for backend / out of scope | all fixes live in `backend/` (V6-23 and V6-21 are info; V6-23's "missing audit-chain alerts" is covered by V6-03 here) |

## V6-03 Tamper detection operationally inert

Confirmed against the code: metric names in `backend/app/metrics.py` (read-only) are exactly `aurora_audit_chain_verifications_total{result}`, `aurora_audit_chain_last_verified_timestamp_seconds`, `aurora_audit_chain_invalid_orgs`, `aurora_audit_chain_unverifiable_orgs`, plus `aurora_rls_check_ok` and `aurora_rls_check_problems{problem}`. `distributed_worker.start_integrity_jobs` starts the job only when an interval is > 0, and the worker serves the default registry on `AURORA_WORKER_METRICS_PORT` (scraped as job `aurora-relay`).

Changed:
- `observability/prometheus/rules/aurora-domain-alerts.yml`: new group `aurora_domain_integrity` with `AuroraAuditChainInvalid` (`max(invalid_orgs) > 0`, 1m, critical/page), `AuroraAuditChainUnverifiable` (`max(unverifiable_orgs) > 0`, 15m, warning), `AuroraAuditChainVerificationStale` (`time() - max(last_verified) > 3600 or absent(...)`, 15m, warning). `max()` is used because the API process also exports these names at the Gauge default 0 (it never runs the job); without `max` the API's 0 would hide the worker's value. Stale header comment ("Not alerted (no such metric): audit-chain verification") rewritten; the header of `aurora-platform-alerts.yml` that claimed audit-chain/RLS/outbox metrics are not exported was corrected too.
- RLS re-check: the existing `AuroraRlsCheckNotOk` (`aurora_rls_check_ok == 0`, any instance) already covers the periodic re-check because the worker sets the same gauge. Its summary/description now says it covers the API startup check and the worker's periodic re-check. Residual: there is no timestamp metric for the re-check, so "the RLS re-check job stopped running" cannot be alerted (a disabled job leaves the worker's gauge at 0, which makes the alert fire, but a job that silently dies after one pass is invisible). Follow-up for backend: add `aurora_rls_check_last_run_timestamp_seconds`.
- `docker-compose.yml` and `docker-compose.app-ha.yml`, service `distributed-worker`: `AUDIT_VERIFY_INTERVAL_SECONDS: ${AUDIT_VERIFY_INTERVAL_SECONDS:-900}`, `RLS_RECHECK_INTERVAL_SECONDS: ${RLS_RECHECK_INTERVAL_SECONDS:-300}`. Compose `environment:` takes precedence over `backend/.env` (which ships `0`). The stale-alert threshold (3600 s) is four audit intervals; documented in the rule comment and `.env.example`.
- `docs/04-operations/runbooks/runbook-audit-chain-verification-failure.md`: "no metric, scheduled verification or log line yet" replaced with the real detection path.
- `observability/prometheus/tests/aurora-domain-alerts-tests.yml`: three new test groups: tampered (invalid=1 after 3 minutes, unverifiable=2, never-advancing timestamp; the API-style 0 series is present to prove `max()`), healthy (timestamp tracks `time()`, nothing fires), metric absent (absent branch fires). The existing RLS test's expected annotation was updated for the new wording.

Verified: see commands 1-2 below (check rules: 20 + 10 rules SUCCESS; test rules SUCCESS for both test files).

Not done: "require a non-zero interval in strict environments" is a `backend/` config change (follow-up for backend).

## V6-04 Backup role can read password verifiers

Confirmed (and reproduced): `pg_read_all_data` includes SELECT on `pg_authid`.

Changed `ha/postgres/provision_ha_roles.sql`: the role keeps `LOGIN BYPASSRLS NOSUPERUSER ...`; `pg_read_all_data` is no longer granted and is REVOKED when the role is already a member (existing clusters); the script then `\connect`s to the application database (`AURORA_DB_NAME`, default `ai_business_os`) and grants `CONNECT`, `USAGE ON SCHEMA public`, `SELECT ON ALL TABLES` and `ALL SEQUENCES IN SCHEMA public`, plus `ALTER DEFAULT PRIVILEGES FOR ROLE <owner> IN SCHEMA public GRANT SELECT ON TABLES/SEQUENCES` (owner = `AURORA_DB_OWNER`, default `aurora`, the Alembic/Patroni owner; tables created by any other role will not be covered automatically). All application tables live in `public` (no `CREATE SCHEMA`/`schema=` in the migrations). The `default_transaction_read_only = on` setting is kept as a cosmetic default only. The SQL header and `runbook-database-restore.md` state that write protection relies on the absence of write grants (to the role and to PUBLIC), not on that setting, which the role can `SET` off. Not done from the review's fix list: `REVOKE TEMPORARY ON DATABASE` (PUBLIC holds it; revoking it from PUBLIC would affect other roles; the role cannot write application data through temp tables) and a restricted `pg_hba` entry for the backup host (the HA `pg_hba` is `0.0.0.0/0` for all roles; changing it affects every client).

Probe (throwaway `postgres:16-bookworm`, owner role `aurora`, FORCE-RLS tables `t1` and `t_later` created before and after provisioning, provisioning run twice, second run rc 0), connected as `aurora_backup` over TCP with the password (this also proves the verifier path works):
- `pg_dump -Fc` rc 0; the dump contains TABLE DATA for both tables, SEQUENCE SET and POLICY entries (so the default privileges cover `t_later`, created after provisioning).
- `SELECT rolname, left(rolpassword,10) FROM pg_authid` -> `ERROR: permission denied for table pg_authid`; `SELECT usename FROM pg_shadow` -> `permission denied for view pg_shadow`.
- A legacy cluster state was simulated (`GRANT pg_read_all_data TO aurora_backup` -> `SELECT count(*) FROM pg_authid` returned 18); re-running the script removed it (`pg_authid` denied again; summary column `pg_read_all_data = f`).
- With `SET default_transaction_read_only=off` in-session: INSERT, UPDATE, DELETE, TRUNCATE on `t1`, `CREATE TABLE public.zz`, `nextval('t1_id_seq')`, `pg_read_file`, `COPY ... TO PROGRAM`, `ALTER ROLE ... SUPERUSER` all denied. It can read all tenants' rows (BYPASSRLS, by design).
- `aurora_monitor` still cannot read application tables.

## V6-08 Patroni REST, Sentinel and etcd without authentication

Confirmed from config. Changes (all secrets from env only, placeholders in `.env.ha.example`; root `.env.example` lists the values that must be duplicated for Compose interpolation):
- Patroni (`ha/patroni/patroni{1,2,3}.yml`, `entrypoint.sh`): `restapi.authentication.username/password` from `PATRONI_RESTAPI_USERNAME/PASSWORD` (rendered by the existing `envsubst` entrypoint, which now also requires them). Patroni's documented behaviour: Basic auth protects the unsafe endpoints (config PATCH/PUT, switchover, restart, reload...); safe GETs (`/health`, `/primary`, `/replica`, `/metrics`) stay open, so HAProxy checks, the container healthcheck and the Prometheus scrape are unaffected. `etcd3.username/password` from `PATRONI_ETCD3_USERNAME/PASSWORD`.
- etcd (`docker-compose.ha.yml`, new `ha/etcd/auth-init.sh`): new one-shot service `etcd-auth-init` (runs in the Patroni image because the etcd image has no shell; uses the v3 JSON gateway with curl). It creates the `root` user (password `ETCD_ROOT_PASSWORD`), a `patroni_rw` role limited to the key prefix `/service/` and the Patroni user, then enables authentication; it is idempotent and syncs passwords/permissions on re-run (rotation). The etcd healthchecks now run as root through `ETCDCTL_USER` (needed: with auth on, an unauthenticated `etcdctl endpoint health` reports "unhealthy cluster"), with `start_period: 150s` because the nodes are unhealthy until the init job ran; Patroni services depend on `etcd-auth-init` completing.
- Redis Sentinel (`docker-compose.ha.yml` sentinel1-3, `ha/redis/sentinel.conf`, `docker-compose.app-ha.yml`): `requirepass` and `sentinel sentinel-pass` (Sentinel-to-Sentinel auth) are appended from `REDIS_SENTINEL_PASSWORD` on every start (the old/rotated lines are deleted first, so existing volumes and rotations work; previously credentials were written only on first start); the entrypoint refuses to start without the variable; the healthchecks authenticate. The four app services that use Sentinel (`backend`, `worker`, `distributed-worker`, `worker-metrics-exporter`) get `REDIS_SENTINEL_PASSWORD` (the client already supports it: `distributed_runtime.py:61`).
- `scripts/dr/ha_preflight.sh`: optional `ETCD_USER=root:<pw>` exported as `ETCDCTL_USER` (never on the command line).

Verified (throwaway containers): see commands 3-6. Not done / disagreement: control ports 8008-8010 and 2379-2382 stay published on 127.0.0.1 because `ha_preflight.sh`, the DR scripts and operators use them (now behind auth); TLS for Patroni/etcd/Sentinel and etcd peer (2380) authentication were not added (would need certificates; client auth over plain HTTP does not stop sniffing on the network); `restapi.allowlist` was not added.

## V6-09 Secret scan misses

Confirmed by probe before the fix; `aurora/aurora/swe_scan.py` now:
- Code-reference filter only applies to snake_case/dotted identifiers that contain a `_` or `.` and are <= 15% digits (plain lowercase hex no longer qualifies); purely alphabetic values need entropy >= 3.8 (random strings count, words like `internationalization` do not).
- Placeholder handling: templating markers (`<...>`, `${`, `{{`, `%(`, `os.environ`, `getenv`) still skip the value; placeholder WORDS (`example`, `changeme`, `sample`, `dummy`, `xxxx`, `your_`, `replace_with`, ...) only count when what remains after removing them is shorter than 8 alphanumerics or only short single-case words. `Zx9Qw3Rt7Yp2Lk5Mn8_sample` is now a finding; `changeme-please`, `your_api_key_here`, `REPLACE_WITH_URL_SAFE_HEX_PASSWORD` are not.
- New rules: quoted passphrases with spaces for password-like names (3-10 words, >= 16 chars, entropy >= 3.3, not ending in punctuation, no message words such as password/enter/must/invalid/the); `url_credentials` (`scheme://user:password@host`, password >= 8 chars, not templated); `bearer_credential` (`Authorization: Bearer|Token|Basic <value>` and bare `Bearer <value>`, value >= 16 chars, entropy >= 3.3, not templated); `prefixed_api_key` (`sk_live_`, `rk_live_`, `pk_live_`, `sk-ant-`, `sk-proj-`, `sk-` with >= 20 body chars and >= 8 distinct characters, so `sk_live_xxxx...` is ignored).
- Tests (`aurora/tests/test_swe_center_inc2.py`): 11 parametrized positive cases (lowercase hex starting with a-f and with a digit, lowercase alphabetic key, `_sample` suffix, passphrase with spaces, two URL-credential forms, `sk_live_`, `sk-ant-`, `Authorization: Bearer`, `'Authorization': 'Bearer ...'`) and 13 benign lines (UI messages, placeholders, `postgresql://user:password@...`, `${DB_PASSWORD}`, f-string Bearer, `sk_live_xxx`, identifiers, plain hash assignment). Test strings are assembled at runtime so the test file contains no scannable secret.
- Known residual (heuristic limits): a lowercase password with a short suffix such as `...-sample` that is all lowercase letters in short segments is still treated as a placeholder; passphrases written as natural English with message words are ignored by design to avoid false positives.

## V6-10 Baseline verifier exit codes

Confirmed. `swe_verifiers.py`: after the existing 125/126/127/timeout (INCONCLUSIVE), 0 (DENY) and 5 (DENY) branches, any exit code other than 1 is now INCONCLUSIVE (which the gate treats as deny); only rc 1 is ALLOW. Tests: baseline parametrized over rc 2, 3, 4, 137, 139 (INCONCLUSIVE, denied) plus rc 1 (ALLOW). Not done: requiring the named test id in the output (the order contract has no test id field, `swe_contract.py`, and the command is arbitrary argv).

## V6-16 `/metrics` published on all interfaces

Confirmed (`docker-compose.yml` `"8000:8000"`, same in `docker-compose.app-ha.yml`). Both files now publish `${BACKEND_BIND_ADDRESS:-127.0.0.1}:8000:8000`. Prometheus scrapes `backend:8000` on the compose network, which a host port binding does not affect; the browser frontend uses `NEXT_PUBLIC_API_URL=http://localhost:8000` and still works on the same host. A deployment that exposes the API remotely must set `BACKEND_BIND_ADDRESS=0.0.0.0` behind a reverse proxy that denies `/metrics` (documented in the compose comments and `.env.example`). The application-level fix (auth or a separate metrics port) is a `backend/` follow-up. Frontend (3000) and Grafana (3001) publishing was out of the finding's scope and not changed.

## V6-17 Sandbox NUL check

Confirmed: `"\\x00" in part` matched the four-character text, not NUL. `aurora/aurora/execution.py`: now `"\x00"` (a real NUL; literal text such as `print('\x00')` is accepted); the constructor additionally refuses a workspace path containing a comma (it is placed in the comma-separated `--mount` option) or NUL. `aurora/tests/test_execution.py`: the existing rejection test now uses a real NUL; new test covers the literal `\x00` text being accepted and the comma path being refused. Not addressed: unbounded workspace disk (needs a quota/volume design; follow-up).

## V6-18 Passwords in provisioning statement text (ha part)

Confirmed for `ha/postgres/provision_ha_roles.sql` (even its `SELECT (:'monitor_password' = '' ...)` check interpolated the plaintext). `ha/postgres/scram_verifier.py` (new, stdlib only) computes the PostgreSQL SCRAM-SHA-256 verifier from an environment variable; `provision-roles.sh` computes both verifiers, unsets the plaintext variables, and the SQL only receives verifiers (`PASSWORD '<SCRAM-SHA-256$4096:...>'`, which the server stores as is). The password sanity checks moved to the shell wrapper; `SET log_statement = 'none'` is also set for the session (and again after `\connect`). The new script is mounted into `ha-db-provision` in `docker-compose.ha.yml`. Verified with the probe above: logging in as `aurora_backup` with the plain password works against a verifier-provisioned role, and the plaintext password does not occur in the container log (grep count 0). Follow-up for the backend agent: `backend/db/provision_app_role.sql` has the same `ALTER ROLE ... PASSWORD %L` pattern (same fix: pass a verifier computed by a wrapper, e.g. with the same `scram_verifier.py` logic).

## V6-24 HA/compose hygiene (not changed)

Out of the requested minimum and a larger refactor: per-service env files for least privilege (patroni/sentinel containers receive every secret through `env_file: ./.env.ha`; note this fix adds more secrets to that file, which makes the split more valuable), `sslmode=disable` on exporters, `pg_hba` `0.0.0.0/0`. Recommended next step: one env file per component.

## Validation commands and results

All run from `c:\Users\hme2\Desktop\ai_business_os_phase`.

1. `MSYS_NO_PATHCONV=1 docker run --rm --entrypoint promtool -v <repo>/observability/prometheus:/p:ro mirror.gcr.io/prom/prometheus:v2.55.1 check rules /p/rules/aurora-domain-alerts.yml /p/rules/aurora-platform-alerts.yml` -> `SUCCESS: 20 rules found`, `SUCCESS: 10 rules found`.
2. `... test rules /p/tests/aurora-domain-alerts-tests.yml /p/tests/slo-burn-tests.yml` -> `SUCCESS` (a first run after adding the new alerts failed only on the RLS annotation wording; fixed and re-run).
3. etcd auth (throwaway `quay.io/coreos/etcd:v3.5.17`, script run from the host with `ETCD_URLS=http://127.0.0.1:23790`): first run enabled auth (rc 0); re-run rc 0; password rotation of the Patroni user rc 0 (old password then rejected, new accepted); wrong root password rc 1. As the `patroni` user: put under `/service/` OK, put `/other` -> `permission denied`, `user list` -> `permission denied`, `member list` and `lease grant` OK; unauthenticated put -> `user name is empty`; unauthenticated `endpoint health` -> `unhealthy cluster` (hence `ETCDCTL_USER` in the healthchecks); `ETCDCTL_USER=root:... endpoint health` -> healthy.
4. Sentinel (throwaway `redis:7.4-alpine` primary + two Sentinels running the exact command text extracted from `docker-compose.ha.yml`): without a password `NOAUTH Authentication required` (including `sentinel monitor evil ...`), wrong password `WRONGPASS`, correct password returns the master with `num-other-sentinels 1` (so Sentinel-to-Sentinel auth works), `get-master-addr-by-name` returns `redis-primary 6379`; after a container restart `/data/sentinel.conf` has exactly one `requirepass` line.
5. Patroni: `patroni --validate-config` on the rendered `patroni1.yml` (patroni 4.0.6): the only complaints were environment-specific (`etcd1` hostname not resolvable outside the stack, `bin_dir` missing in a python image); no complaint about `restapi.authentication` or the `etcd3` credentials. A probe of Patroni's etcd3 DCS client against the authenticated etcd did NOT complete (the container hung for ~9 minutes during/after pip install and was stopped), so Patroni-with-etcd-auth is unverified; only the etcd side was exercised (command 3).
6. Postgres provisioning probe: see V6-04 / V6-18 above (provisioning twice rc 0, dump rc 0, `pg_authid` denied, writes denied, plaintext password absent from the server log).
7. `docker compose -f <file> config -q` in a scratchpad copy with placeholder env files (`backend/.env`, `.env`, `.env.ha`): `docker-compose.yml` rc 0, `docker-compose.ha.yml` rc 0, `docker-compose.app-ha.yml` rc 0; with `ETCD_ROOT_PASSWORD` removed the HA file fails fast (`required variable ETCD_ROOT_PASSWORD is missing a value`). Rendered config shows `host_ip: 127.0.0.1` for port 8000 and `AUDIT_VERIFY_INTERVAL_SECONDS: "900"` / `RLS_RECHECK_INTERVAL_SECONDS: "300"` on the worker, `REDIS_SENTINEL_PASSWORD` on the four app services.
8. `sh -n` on `ha/etcd/auth-init.sh` and `ha/postgres/provision-roles.sh`, `bash -n scripts/dr/ha_preflight.sh`: OK.
9. aurora tests: `.venv/Scripts/python.exe -m pytest aurora/tests/test_swe_center_inc2.py aurora/tests/test_execution.py aurora/tests/test_swe_center.py -q -p no:cacheprovider` -> `134 passed, 6 skipped in 644.90s`. Docker-gated (execution.py was touched): `AURORA_RUN_DOCKER_TESTS=1 .venv/Scripts/python.exe -m pytest aurora/tests/test_swe_center_inc2.py -q -p no:cacheprovider -k docker` -> `2 passed, 78 deselected in 104.58s` (real sandbox with the digest-pinned python image).

## Unverified

- The full HA stack was not started: Patroni REST authentication at runtime (including member-to-member calls and `patronictl` with the rendered credentials), Patroni against the authenticated etcd (only the etcd side and the config validation were exercised), HAProxy checks after the change, the `etcd-auth-init` compose wiring (`depends_on`/`start_period` timing on a cold start), Sentinel failover with the new credentials and the backend's Sentinel client password path (`redis-cli` was used instead of redis-py).
- `provision-roles.sh` as a whole (the python step inside the Patroni image); its SQL and `scram_verifier.py` were tested separately.
- Prometheus alert behaviour against live metrics (unit tests only).
- Existing HA volumes: upgrade steps (add the new variables to `.env.ha` and the root `.env`; `etcd-auth-init` runs on the next `up`).

## Still open in this part's scope (not backend)

- V6-17: bound the sandbox workspace disk (quota/size-limited volume) if the sandbox runs untrusted jobs.
- V6-24: split `.env.ha` per component, TLS for exporters, restrictive `pg_hba`.
- V6-08: TLS and etcd peer authentication, `restapi.allowlist`.

## Follow-ups for the backend agent

- V6-18: `backend/db/provision_app_role.sql` password-in-statement-text (use a client-computed SCRAM verifier or equivalent).
- V6-03: require a non-zero `AUDIT_VERIFY_INTERVAL_SECONDS`/`RLS_RECHECK_INTERVAL_SECONDS` in strict environments; add an `aurora_rls_check_last_run_timestamp_seconds` gauge so a dead RLS re-check can be alerted.
- V6-16: authenticate `/metrics` or serve it on a separate internal port.
- Findings V6-01, -02, -05, -06, -07, -11, -12, -13, -14, -15, -19, -20 are `backend/` fixes and were not touched.
