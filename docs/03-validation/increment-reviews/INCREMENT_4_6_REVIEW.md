# Increment 4-6 adversarial review

Reviewer: independent verifier (read-only on product code). Target: commit `5d128a786a608e21b10be348fb8dd784eaa5ed00` (branch `feature/aurora-enterprise`), delta since `c3cfdcc`, plus the increment-4 code that was already in `c3cfdcc` (`kernel_stores.py`, migrations 0027/0028, `provision_app_role.sql`).

Method note: the verifier worktree was checked out at `5d43fbe` (an older commit, without increment 6), so the exact tree of `5d128a7` was exported with `git archive` into the scratchpad (`...\scratchpad\verifier6\src`) and all line numbers refer to that tree. Probes ran against a private throw-away database on the shared PG16 server (dropped afterwards). Probe scripts: `...\scratchpad\verifier6\probe_pg.py`, `probe_authid.py`, `probe_chain.py`. No product code was modified; no tests from the repo were run (all evidence below is from purpose-built probes or code reading, each marked).

Evidence tags: **[PROBE]** = executed and observed; **[CODE]** = code reasoning only.

## Summary

| Severity | Count |
|---|---|
| high | 1 |
| medium | 8 |
| low | 9 |
| info | 6 |

## Findings

### V6-01 (high) Keyed audit chain can be fully forged by a DB-only attacker by rewriting it as legacy rows
- File: `backend/app/enterprise_core.py:218-221` (legacy branch accepted unconditionally), `:238-242` (head check), `backend/app/config.py:65-79` (production requires a key but verification never requires keyed rows).
- Description: the verifier accepts `hash_alg IS NULL` rows (unkeyed SHA-256) anywhere a keyed row has not yet been seen. An attacker with write access to `enterprise_audit_events` + `enterprise_audit_heads` and no key can set `hash_alg/hash_key_id` to NULL on every row, recompute plain SHA-256 over the (edited) content, and fix the head. The "downgrade" rule only fires if a keyed row survives.
- Failure scenario: attacker edits seq 3's `details` (e.g. removes an `authz.deny`), clears alg/key id on all rows, recomputes the unkeyed chain and updates the head row. `/audit-events/verify` and the integrity job report `valid: true`. This defeats the headline claim of increment 6 ("attacker without the key cannot forge").
- Evidence **[PROBE]** (`probe_chain.py`, PG): baseline keyed chain of 5 valid; after rewrite as legacy + head fix: `{'valid': True, 'checked': 5}`. The increment-6 doc (threat model, lines 56-60) admits this limitation, but the production config still lets it through and the fix is cheap.
- Fix: in production (key configured) reject any legacy row at or after a configured/recorded "keyed since" boundary; best: store the first keyed seq per org (or a global cutover seq) somewhere the DB attacker cannot rewrite (config/env, or inside an HMAC-authenticated head), and treat legacy rows above it as `downgrade`. For deployments that start keyed from seq 1, set the floor to 1.

### V6-02 (medium) Head table is unauthenticated: tail truncation and whole-chain deletion pass verification
- File: `enterprise_core.py:238-242`.
- Description: head is compared with plain `==` to the recomputed tail and carries no MAC. Deleting the tail events and setting the head to the new last row is undetectable; so is deleting all events and the head.
- Evidence **[PROBE]**: keyed chain, delete seq>3 and set head (seq 3, that row's hash): `valid True checked 3`. Delete all events and head: `valid True checked 0`. Only truncation without a head edit is caught (`head_mismatch`). The doc says "Tail truncation / head tampering detection is as before"; the `verify_audit_chain` docstring ("Detects ... tail truncation. WITHOUT the key cannot forge") overstates this.
- Note: the app role cannot delete audit events (privileges revoked) but does hold UPDATE on the head; DB owner/superuser can do all of it.
- Fix: HMAC the head row (org, seq, event_hash, key id) with the audit key; add external anchoring (periodic export of the head MAC to WORM storage).

### V6-03 (medium) Tamper detection is operationally inert by default: no alert, job off by default
- Files: `observability/prometheus/rules/*.yml` (no rule references `aurora_audit_chain_*`; `grep audit_chain observability/` returns nothing); `aurora-domain-alerts.yml:2-3` still says audit-chain verification is "not alerted (no such metric)" although increment 6 added the metrics; `backend/.env.example:31-32` defaults `AUDIT_VERIFY_INTERVAL_SECONDS=0`, `RLS_RECHECK_INTERVAL_SECONDS=0`; neither is set in any compose file.
- Failure scenario: a chain is tampered with; nothing runs the verifier periodically in the shipped compose stack, and even if enabled the gauges `aurora_audit_chain_invalid_orgs` / `_unverifiable_orgs` / `_last_verified_timestamp_seconds` page nobody. Only a log line is emitted. The runbook `runbook-audit-chain-verification-failure.md` therefore has no trigger.
- Evidence **[CODE]** + grep. Fix: add alerts (`invalid_orgs > 0` critical, `unverifiable_orgs > 0` warning, `time() - last_verified > 2*interval` plus absent()), enable the jobs in compose/production defaults, and require a non-zero interval in strict environments.

### V6-04 (medium) Backup role can read all password verifiers (`pg_read_all_data` includes `pg_authid`)
- File: `ha/postgres/provision_ha_roles.sql:50`.
- Description: `pg_read_all_data` grants SELECT on every table including system catalogs. The `aurora_backup` role (BYPASSRLS, so it also bypasses all tenant isolation by design) can read SCRAM verifiers of the cluster superuser, `replicator`, `aurora_app` and every other role, enabling offline cracking and then privilege escalation to superuser. The role description ("read-only, no superuser") understates this.
- Evidence **[PROBE]** (`probe_authid.py`): a role created with exactly the provisioned attributes (`NOSUPERUSER BYPASSRLS`, `pg_read_all_data`) ran `SELECT rolname,left(rolpassword,14),rolsuper FROM pg_authid`: 2 rows readable, 1 superuser verifier visible, prefix `SCRAM-SHA-256$`; `pg_shadow` readable too.
- Write path **[PROBE]** (`probe_pg.py`): `default_transaction_read_only=on` is only a default; the role can `SET default_transaction_read_only = off` (SHOW returned `off`). It then still could NOT write: INSERT/UPDATE/DELETE/TRUNCATE on application tables, `nextval`, `CREATE TABLE` in `public`, `COPY ... PROGRAM`, `lo_import`, `pg_read_file` were all denied (permission denied). It CAN create TEMP tables and read all tenants' rows. So the read-only setting is cosmetic; the real protection is the absence of write grants, which holds today. A future `GRANT` to PUBLIC or default privileges would silently open writes.
- Fix: replace `pg_read_all_data` with `GRANT SELECT ON ALL TABLES/SEQUENCES IN SCHEMA public` + `ALTER DEFAULT PRIVILEGES` for future tables (pg_dump of one database needs nothing more), keep BYPASSRLS; `REVOKE TEMPORARY ON DATABASE`; restrict `pg_hba` for this role to the backup host.

### V6-05 (medium) Outbox relay dead-letters real events during Redis/Sentinel failures
- File: `enterprise_core.py:471-478` (`_TRANSIENT_NAMES`, exact-class-name match), `:538-546`.
- Description: classification is by exact class name or builtin exception type. Redis exceptions that are not named in the set, or that subclass redis `ConnectionError`/`ResponseError` under another name, are treated as poison and counted against the head event; after 5 attempts (about 15 s with the loop's 1/2/4/8 s backoff) the event is dead-lettered and the relay moves on to the next one, which then suffers the same fate while the outage lasts.
- Evidence **[PROBE]** (`_is_transient_publish_error` on real redis-py exceptions): `redis.sentinel.MasterNotFoundError` -> transient=False; `AuthenticationError` -> False; `OutOfMemoryError` -> False; `NoPermissionError` -> False (ConnectionError, TimeoutError, BusyLoadingError, ReadOnlyError, ClusterDownError -> True). Sentinel mode is exactly what increment 5 wires (`distributed_runtime.redis_client`), and `MasterNotFoundError` is what the Sentinel client raises while no master is elected; Redis OOM and a NOAUTH after a failover with a wrong password are similar.
- Failure scenario: a Sentinel failover leaving no master for >15 s silently dead-letters tenant events (including `agent.kill_switch.changed`), which are not retried automatically; only `AuroraOutboxDeadLettered` (warning/ticket) fires.
- Fix: classify with `isinstance(exc, redis.exceptions.RedisError)` minus an explicit poison list (`ResponseError` subtypes that are about the payload, e.g. `DataError`/`InvalidResponse`), or treat only payload-specific errors as poison and everything else as transient.

### V6-06 (medium) Tenant-scoped session can delete or re-label the GLOBAL kill-switch row (RLS policy gap)
- File: `backend/alembic/versions/0027_kernel_state_stores.py:70-73`.
- Description: `USING (scope='global' OR ...)` makes global rows visible to tenant-scoped sessions, and for DELETE the policy applies only `USING`. A tenant-scoped session can therefore DELETE the global row; an UPDATE that rewrites `scope='tenant', tenant_id=<own org>` passes `WITH CHECK`, silently turning the global kill switch off. Needs an injection/bug in a tenant-scoped code path, so defence in depth rather than directly exploitable.
- Evidence **[PROBE]** (policy text copied from the migration, NOBYPASSRLS DML-only role, `app.current_org_id=1`): `DELETE ... WHERE scope='global'` -> rowcount 1; `UPDATE ... SET scope='tenant', tenant_id='1' WHERE scope='global'` -> rowcount 1. Read of another tenant's row: 0 rows (isolation for reads/writes of tenant rows holds).
- Fix: split policies: `FOR SELECT USING (scope='global' OR ...)`, and `FOR INSERT/UPDATE/DELETE` restricted to `(org IS NULL OR (scope='tenant' AND tenant_id=org))` in USING as well.

### V6-07 (medium) "Unset org context = unrestricted" makes RLS fail-open
- Files: 0024/0027 policies; `integrity_jobs.py`, `metrics.py` rely on it explicitly (unscoped gauges); `outbox relay`.
- Description: every policy is `org IS NULL OR tenant matches`. Any new code path that forgets `set_rls_org` (or a session that ran `RESET`/new transaction without the session-info hook) reads and writes every tenant's rows, and nothing alerts. Deliberate (documented), but it means RLS is defence in depth only; the periodic `rls_policy_problems` check verifies only that a policy named `tenant_isolation` exists and RLS is forced, not its definition.
- Also: legacy tenant tables (`customers`, `finance_entries`, `memberships`, `products`, `notifications`, `knowledge_documents`, `audit_logs`, `projects`, `agents`, `software_*`, ...) carry `company_id` but have no RLS (`RLS_PROTECTED_TABLES` has 9 entries). Pre-existing, but "RLS is enforced" statements must be scoped to those 9 tables. **[CODE]** (model/column enumeration).
- Fix: separate low-privilege "system" role or an explicit `app.rls_bypass` GUC for workers/relay so unset means deny for the API role.

### V6-08 (medium) Patroni REST API, Sentinel and etcd are unauthenticated on the shared network
- Files: `ha/patroni/patroni1.yml:4-6` (no `restapi.authentication`), `ha/redis/sentinel.conf:16` (`protected-mode no`, no requirepass), `docker-compose.ha.yml` etcd (`--listen-client-urls=http://0.0.0.0:2379`, no auth/TLS).
- Description: any container on `aurora-ha` can call Patroni `PATCH /config` (set `archive_command` = code execution on the DB node), `POST /switchover`, `/restart`; run `SENTINEL SET/MONITOR/FAILOVER` (redirect every client, which then sends `REDIS_PASSWORD` to a rogue master); or write etcd directly. Ports 8008-8010 and 2379-2382 are also published on 127.0.0.1.
- Evidence **[CODE]** (config inspection; the stack was not started). Fix: `restapi.authentication` + TLS; `requirepass`/ACL on Sentinels (`REDIS_SENTINEL_PASSWORD` is already supported by the client); etcd auth or mTLS; do not publish control ports even on loopback.

### V6-09 (medium) Secret scan misses common secret shapes (design bug in the "code reference" filter)
- File: `aurora/aurora/swe_scan.py:59-62` (`re.fullmatch(r"[a-z_][a-z0-9_.]*", value)` skip), `:40-43` (`_PLACEHOLDER` is a substring search on the value).
- Evidence **[PROBE]** (`scan_line`): `secret_key = "a1b2c3d4e5f60718293a4b5c6d7e8f90"` -> no finding (lowercase hex starting with a-f is swallowed by the "snake_case identifier" filter, about 37% of lowercase hex tokens); the same token starting with a digit -> finding. `api_key = "qwertyuiopasdfghjklzxcvbn"` -> none. `password = "Zx9Qw3Rt7Yp2Lk5Mn8_sample"` -> none (any value containing "sample/example/dummy/xxxx/..." is whitelisted). A password with spaces -> none. `DATABASE_URL = "postgresql://u:Zx9Qw3Rt7Yp2@db/x"`, `sk_live_...`, `Authorization: Bearer ...` -> none. Mixed-case base64 and JSON `"password": "..."` are caught.
- Impact: the verifier is the L2 gate; a worker can smuggle a hex secret or a "sample"-suffixed one past `swe.secret_scan`. The docs call it "high-confidence only" (limited scope accepted), but the filters are easy to trip unintentionally and trivially to evade.
- Fix: apply the identifier filter only when the value contains no digits-heavy/hex pattern (require at least one `.`/`_` or an alphabetic-only dictionary check); match `_PLACEHOLDER` on the whole value or a token, not as a substring; add URL-credential and `sk_live_`/`Bearer` patterns.

### V6-10 (low) Baseline verifier treats any non-0/5/125-127 exit as "target test fails"
- File: `swe_verifiers.py:346-360`.
- Description: rc 2 (pytest interrupted/collection error), 3, 4 (usage error), 137 (OOM kill), 139 and 1 all return ALLOW ("target test fails on the base tree"). A broken command or an OOM-killed run therefore satisfies "fails before the patch". Only the order's own (trusted) command is run, so exploitation requires a misconfigured/hostile order, but the verifier then proves nothing.
- Evidence **[CODE]**. Fix: allow only rc==1 (and require the named test id in output) or make other codes INCONCLUSIVE.

### V6-11 (low) Verification can raise instead of returning "invalid" on malformed hash data
- File: `enterprise_core.py:230` (`hmac.compare_digest(row.event_hash, expected)`).
- Description: `compare_digest` raises `TypeError` for non-ASCII `str` (or NULL). `event_hash` is `varchar(64)` and a DB attacker can store `é`*64. Verification then crashes: `/audit-events/verify` returns 500, and the integrity job counts the org as `error` (unverifiable), never `invalid`.
- Evidence **[PROBE]** (python): `compare_digest('é'*64,'a'*64)` -> `TypeError: comparing strings with non-ASCII characters is not supported`. Fix: compare `.encode()` bytes after validating `^[0-9a-f]{64}$`, returning `valid: false` otherwise.

### V6-12 (low) False "head_mismatch" under concurrent writes
- File: `enterprise_core.py:211-242`.
- Description: the chain is streamed and the head loaded afterwards in the same READ COMMITTED transaction without locking; an event appended between the two statements makes `head.seq == checked + 1` and the org is reported invalid (and `AUDIT_CHAIN_INVALID_ORGS` incremented) although nothing is wrong. Same for the API verify endpoint on active tenants.
- Evidence **[CODE]** (no concurrent probe run; `app/db.py` sets no isolation level). Fix: `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ` for the verify transaction, or read head first and verify only up to `head.seq`.

### V6-13 (low) Retired key can re-sign the tail (no key-order check)
- File: `enterprise_core.py:222-229`; `audit_keys.py` (previous keys accepted for verification indefinitely).
- Description: nothing enforces monotonic key ids. An attacker who obtained a retired key (kept in `AUDIT_HMAC_PREVIOUS_KEYS` forever, per the rotation advice) can truncate the tail and append events signed with that retired key; the chain verifies (given the head fix of V6-02). **[CODE]**. Fix: record key rotation boundaries (seq at which each key became current) in config and reject keyed rows using an older key after a newer one.

### V6-14 (low) Kill-switch PUT: stale `previous`/`changed` under concurrency; check-then-act window
- Files: `kill_switch_api.py:60-64`, `kernel_stores.py:237-243`.
- Description: `write_tenant_kill` reads the previous value then upserts without a lock; the audit-chain lock is taken only afterwards (`append_audit_event`). Two concurrent PUTs both read `previous=off`; the second waits on the row lock, then overwrites; its audit event and metric claim `changed=true, previous=off` though the actual previous state was `on`. The final state is correct (last writer wins) but audit details can be wrong. Also a tool call that passed `kill_switch` check (`tool_gateway.py:196`) before the flip continues running (inherent TOCTOU).
- Authz/atomicity confirmed OK: `agents.manage` (owner/admin) is required, the authz event is committed first, state + audit + outbox commit together, rollback restores in-memory state, the global switch has no endpoint. Kill is read per call from the DB on every gateway call (`PgKillSwitchStore` has no cache) so it does block subsequent tool calls (see claims below). **[CODE]**. Fix: `SELECT ... FOR UPDATE` / `INSERT ... RETURNING` with the old value via a CTE.

### V6-15 (low) In-memory kill switch (non-persistent mode) is per process
- File: `agent_kernel.py:273-282`, `kill_switch_api.py:60-62`. If `default_kernel_stores()` returns None (e.g. no PostgreSQL stores) the PUT only flips the state of the one API process that served it (documented in the response field `persistence: process_memory`). Other replicas and the worker keep running tools. **[CODE]**.

### V6-16 (low) `/metrics` published on all interfaces with no auth
- File: `docker-compose.yml:67` (`"8000:8000"`), `app/api.py:705`. The endpoint exposes route counters, problem codes, outbox backlog/dead-letter counts, number of tenants under kill switch. Code comment says "restrict at network layer"; the shipped compose does not. No tenant ids leak (cardinality reviewed below). **[CODE]**.

### V6-17 (low) Sandbox: `"\\x00"` check never matches a NUL byte, workspace disk not bounded, comma in path
- File: `aurora/aurora/execution.py:79`. `"\\x00" in part` tests for the four-character text `\x00`, not a NUL character (a NUL arg reaches `subprocess` and raises ValueError, which `execute` does not catch; and legitimate argv containing the literal text `\x00`, e.g. `python -c "print('\x00')"`, are wrongly rejected). The RW workspace bind mount has no size limit (only `/tmp` tmpfs is capped at 64m), so a job can fill the host disk; `--mount ...src=<path>` breaks (option injection) if the workspace path contains a comma. Container flags otherwise good: `--network=none --read-only --cap-drop=ALL no-new-privileges, pids/memory/cpu/swap limits, non-root, digest-pinned image`. **[CODE]**.

### V6-18 (low) Provisioning SQL puts passwords into statement text
- Files: `backend/db/provision_app_role.sql`, `ha/postgres/provision_ha_roles.sql` (`ALTER ROLE ... PASSWORD %L` via `\gexec`). Safe from argv, but the statement is visible in `pg_stat_activity` to `pg_monitor` members (including `aurora_monitor`) while it runs and is written to the server log on error (`log_min_error_statement`) or if `log_statement` is ever `ddl`. Not used with `SET password_encryption` issues. **[CODE]**. Fix: `\password`-style client-side hashing (`ALTER ROLE ... PASSWORD 'SCRAM-SHA-256$...'`) or `SET log_statement='none'` for the session.

### V6-19 (info) Idempotency reservation / takeover
- `idempotency_reserve` (`enterprise_core.py:335-370`): reservation is committed before side effects; unique-violation re-read; stale takeover by compare-and-swap on `created_at`. Residual: a live request that runs longer than the 15 min TTL is taken over and the work can execute twice; `idempotency_complete` updates by key without an ownership token, so the slower original can overwrite the new owner's stored response. Acceptable trade-off, but worth a note. **[CODE]**.

### V6-20 (info) Outbox ordering by `seq`
- `seq` is assigned at INSERT (nextval), not at commit, so with concurrent transactions event 11 can commit and be relayed before event 10 (relay orders only among already-committed rows). Per-aggregate ordering holds only when writers are serialised (the audit lock serialises per org, outbox inserts are not). **[CODE]**. The advisory-lock handling itself (dedicated connection, liveness probe before each publish, invalidate on unlock failure) looks right.

### V6-21 (info) Grants in `provision_app_role.sql`
- App role: NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION, no CREATE on schema, DML on all tables (including `kernel_manifests`/`kernel_tool_pins`, which have no RLS and are platform-wide), `alembic_version` revoked, audit events UPDATE/DELETE/TRUNCATE revoked, head DELETE/TRUNCATE revoked. Appropriate. Note the head keeps UPDATE (V6-02) and default privileges grant full DML on all future tables including any future append-only table until explicitly revoked. **[CODE]**.

### V6-22 (info) Key-handling review (audit keys)
- Key material never appears in `repr`, errors or metrics (`AuditKeyRing.__repr__` shows ids; config errors use ids/lengths only; verify results carry `key_id`, never bytes). Constant-time `compare_digest` is used for row hashes; head comparison is a plain `==` (not secret, not authenticated, see V6-02). Algorithm/key id are included in the HMAC input (confirmed: swapping `hash_key_id` -> `key_unavailable`; empty-string alg -> `unknown_algorithm` **[PROBE]**). Production validation (`config.py:65-79`): key required, >=32 chars, not equal to JWT/bootstrap secrets, previous keys also >=32; bypassable only if `ENVIRONMENT` is not `production`/`prod` (`staging`, `live`, `prd` skip the check in `validate_settings`, although `is_strict_environment` in enterprise_core treats them as strict; inconsistent) **[CODE]**. Previous keys with `,` in the key are unparseable (info).

### V6-23 (info) Metrics cardinality and alert-metric consistency
- No organization/user/task ids in labels (reviewed `metrics.py`: `kind`, `status/code` from closed sets, `scope/state`, `problem` classes, `code` capped at 64 distinct + `other`). `worker_metrics_exporter` labels `worker_id/role/host` are bounded by the worker fleet and cleared each pass. All `aurora_*` metric names used by alert rules and tests exist in code (script comparison of rule/test names vs `Counter/Gauge/Histogram/MetricFamily` definitions: only recording-rule/group names were unmatched). Missing: audit-chain alerts (V6-03). **[PROBE]** (script) + code.

### V6-24 (info) HA/compose hygiene
- HAProxy: no secrets in config; only `/metrics` served on 8404 (everything else 404), published to 127.0.0.1; 5433 not published; `shutdown-sessions` on leader change. OK. Redis/Postgres passwords are passed in container command lines (`--requirepass "$$REDIS_PASSWORD"`) and every HA container loads the whole `.env.ha` (patroni/sentinel containers receive all passwords incl. `AURORA_APP_DB_PASSWORD`, `REDIS_PASSWORD`): least-privilege violation. `pg_hba host all all 0.0.0.0/0 scram-sha-256` is only reachable on the docker network. Exporters connect with `sslmode=disable`. **[CODE]**.

## Claims confirmed

- Kill switch API: permission `agents.manage` for writes, authz audit committed first, state + `agent.kill_switch.changed` audit + outbox event in one transaction and rolled back together; only the tenant switch is exposed; unknown fields rejected (`extra=forbid`). **[CODE]**
- Kill switch blocks tool calls: `ToolGateway.call` checks `is_global()`/`is_tenant(tenant)` before touching args on every call, store has no cache, tenant id strings match (`str(org)`). Fails closed on DB error (exception). **[CODE]**
- RLS: tenant-scoped sessions cannot see another tenant's `kernel_kill_switches` row (0 rows returned in probe); new tables `kernel_agent_executions`, `kernel_kill_switches`, `kernel_tenant_allowlists` have forced RLS; manifests/grants/pins are platform-wide by design. **[PROBE]/[CODE]**
- App role provisioning does not grant superuser/BYPASSRLS/CREATE and revokes audit mutation rights. **[CODE]**
- Backup role cannot write with its actual grants even after turning read-only off (probe list in V6-04). **[PROBE]**
- Audit chain: edit/reorder/mid-deletion detection, key-id swap and empty algorithm fail closed, legacy-after-keyed downgrade rejected, truncation without head edit detected, `key_unavailable`/`unknown_algorithm` counted as error (not valid) in `verify_all_audit_chains`; per-org RLS-scoped sessions in the integrity job. **[PROBE]/[CODE]**
- Alert rules reference only metrics that exist. **[PROBE]**
- Sandbox container flags as documented; timeout path kills and confirms removal. **[CODE]**
- SWE verifiers: subject digest bound to the proposal, INCONCLUSIVE results are `allowed=False` in `trust.py:296-303`, redaction applies to test output (`redact_output`), snapshot refuses symlinks, diffs with renames/modes/binary are refused. **[CODE]**

## Claims not verified

- Full test suites of increments 4-6 (not re-run; no repo tests executed by this verifier).
- Live behaviour of Patroni/HAProxy/Sentinel/Prometheus/Alertmanager (stack not started); Sentinel failover behaviour of redis-py (V6-05 is based on exception classification, not an observed failover).
- Concurrent behaviours (V6-12, V6-14, V6-19, V6-20) are code-reasoned only.
- Whether `default_kernel_stores()` returns None in any production deployment (affects V6-15).
- That ruff finding messages in evidence cannot echo secret text (static-analysis messages are not passed through `redact_output`); not probed.
- Docs-only claims (DR drill timings, restore evidence under `ha/dr-drill/evidence`) were not re-executed; evidence files exist in the tree but were not validated.
- Frontend changes (increment 1 dashboard) and Grafana dashboards were out of scope.
