# Audit integrity - Increment 6

Scope: keyed (HMAC-SHA256) audit chain with key rotation, scheduled chain verification, periodic RLS re-check,
`aurora_tool_denials_total`. Tests: `backend/tests/test_audit_integrity_increment6.py`.

## 1. Keyed audit hash

### Design
* `enterprise_audit_events` gets two nullable columns (migration `0029_audit_keyed_hash`): `hash_alg`, `hash_key_id`.
  `NULL/NULL` = legacy unkeyed SHA-256 (all existing rows; never rewritten - the table is append-only).
* New events, when a key is configured: `hash_alg='hmac-sha256'`, `hash_key_id=<id>`,
  `event_hash = HMAC-SHA256(key, canonical_json)`. The canonical JSON is the legacy one plus `hash_alg` and `hash_key_id`,
  so the algorithm and key id are authenticated (they cannot be swapped without the key). Legacy canonical form is
  unchanged (`compute_event_hash`), so old chains verify byte-for-byte as before.
* No key configured (development/test only): new events stay legacy/unkeyed, exactly the old behaviour.
* `verify_audit_chain` (also behind `GET /api/v1/organizations/{id}/audit-events/verify`) verifies mixed chains and now
  also returns `segments`: consecutive runs `{alg, key_id, from_seq, to_seq, count}` (`alg` = `sha256` for legacy,
  `hmac-sha256` for keyed). Key ids are not secret; key material is never returned or logged.
* Fail closed (never `valid`):
  * recorded key id not in the key ring -> `valid:false, reason:"key_unavailable", key_id:<id>`;
  * unknown `hash_alg` -> `reason:"unknown_algorithm"`;
  * a legacy row AFTER a keyed row -> `reason:"downgrade"`;
  * invalid key configuration -> treated as no keys (keyed rows become `key_unavailable`).
* Comparison uses `hmac.compare_digest`.

### Configuration (env, via `app/config.py`; read at call time)
| Variable | Meaning |
|---|---|
| `AUDIT_HMAC_KEY` | current signing key. Production: REQUIRED, >= 32 chars, must not equal `JWT_SECRET`/`BOOTSTRAP_TOKEN`. Generate: `openssl rand -hex 32`. |
| `AUDIT_HMAC_KEY_ID` | id of the current key, stored per event; `[A-Za-z0-9_.-]{1,32}`, default `k1`. |
| `AUDIT_HMAC_PREVIOUS_KEYS` | `id1:key1,id2:key2` retired keys, used for verification only. Ids must differ from the current id; production keys >= 32 chars. |
| `AUDIT_VERIFY_INTERVAL_SECONDS` | scheduled verification period in the worker; `0` (default) = off. |
| `RLS_RECHECK_INTERVAL_SECONDS` | periodic RLS re-check period in the worker; `0` (default) = off. |

`validate_production_settings` (environment `production`/`prod`, existing pattern) raises `RuntimeError` for a missing, short,
reused or malformed key / previous-keys value. Messages never contain key material; the key ring's `repr` hides key bytes.
NOTE: deployment env files / compose files (out of scope for this increment, not edited) must now provide `AUDIT_HMAC_KEY`
to the API, or the API will refuse to start in production.

### Key rotation
1. Generate a new key. Set `AUDIT_HMAC_KEY=<new>`, `AUDIT_HMAC_KEY_ID=k2`, `AUDIT_HMAC_PREVIOUS_KEYS=k1:<old>`; restart API and workers.
2. New events use `k2`; old `k1` events still verify (segments show both ids).
3. Never drop a retired key while events signed with it exist: verification of those chains fails closed (`key_unavailable`).
   Keep retired keys as long as the audit retention requires. (Re-signing history is not supported: the table is append-only.)
4. During a rolling deploy, a replica without the new previous key reports `key_unavailable` for events written by upgraded
   replicas: roll the key config to all replicas before/with the code, and expect transient `error` results otherwise.

### Threat model (honest)
* Protects against: an attacker with DATABASE write access only (e.g. a superuser who bypasses the append-only trigger with
  `session_replication_role=replica`) who edits an event and recomputes the chain. They cannot compute valid HMACs without the key,
  so verification fails at the first rewritten keyed event (tested on PostgreSQL, including the unkeyed-style recomputation).
* The key MUST live outside the database and outside anything the DB-only attacker can read (secret manager / orchestrator
  secret / env of API+worker processes only). Never store it in a table, in backups next to the DB dump, or in the repo.
* An attacker who also has the key (compromised API/worker host or secret store) CAN forge a valid chain. HMAC does not help there;
  external anchoring (periodically publishing the head hash to WORM storage / a transparency log) would, and is NOT implemented.
* Legacy (pre-0029) segments are unkeyed and remain forgeable by a DB-only attacker. A DB-only attacker could also rewrite an
  entire chain, including the keyed part, as legacy rows: that is detected only because of the "no legacy after keyed" rule when
  any keyed row survives, NOT when the whole chain is replaced by legacy rows and the head is rewritten consistently
  (nothing outside the DB records "this org had keyed events"). Mitigation requires external anchoring (not done).
* Deleting the whole chain and head is not detectable by the chain alone (also pre-existing).
* Tail truncation / head tampering detection is as before (head table compared with the recomputed tail).
* The key does not provide confidentiality of audit contents.

### Upgrade steps for existing deployments
1. Deploy code and run `alembic upgrade head` as the OWNER role (adds two nullable columns; a plain `ADD COLUMN`, allowed by the
   append-only trigger; no row is rewritten). The app role needs no new grant (it INSERTs the new columns; existing table grants cover them).
2. Set `AUDIT_HMAC_KEY` / `AUDIT_HMAC_KEY_ID` for API and worker, restart. Existing events remain legacy and verify; new events are keyed.
   Verify via the verify endpoint: `segments` shows a legacy segment followed by a keyed one.
3. Optionally enable `AUDIT_VERIFY_INTERVAL_SECONDS` and `RLS_RECHECK_INTERVAL_SECONDS` on the distributed worker (and
   `AURORA_WORKER_METRICS_PORT` to expose the metrics).
4. Downgrade of 0029 refuses (RuntimeError) once any keyed event exists, because the columns could not be dropped without making
   those events fail verification. Downgrade is possible (and tested) on a database that never wrote keyed events.

## 2. Scheduled audit-chain verification (`app/integrity_jobs.py`)
* Runs in the `distributed_worker.py` process as a daemon thread next to the outbox relay (`start_integrity_jobs`), only when
  `AUDIT_VERIFY_INTERVAL_SECONDS > 0` or `RLS_RECHECK_INTERVAL_SECONDS > 0`. First run immediately, then every interval. A job
  exception is logged and never stops the loop. Several workers may run it: read-only, redundant but harmless.
* RLS: the policies are unrestricted only while `app.current_org_id` is unset, but the job does not rely on that. It lists
  organizations (`companies` has no RLS) and verifies each in its OWN session/transaction with `set_rls_org(org)`, so it sees exactly
  what the API sees for that org. The app role stays NOSUPERUSER NOBYPASSRLS; no grant was added (tested on PostgreSQL as such a role).
* Cost: each sweep streams every org's whole chain (O(total events)); choose the interval accordingly (e.g. 3600 s).
* Metrics (worker process; no org label anywhere):
  * `aurora_audit_chain_verifications_total{result="valid|invalid|error"}`: per organization per sweep. `error` = could not be
    verified (DB error, unknown key id/algorithm) - never counted as valid.
  * `aurora_audit_chain_last_verified_timestamp_seconds`: set when a sweep finished with NO `error`; an invalid chain does not
    block it (invalid is a verdict, not a failure to verify). Alert on staleness.
  * `aurora_audit_chain_invalid_orgs`: organizations proven invalid in the last sweep (gauge); also
    `aurora_audit_chain_unverifiable_orgs` for the `error` ones.
* Logging: invalid chain -> `ERROR "audit chain INVALID"` with `extra` `event=audit_chain_invalid, organization_id, reason,
  first_invalid_seq, checked`; unverifiable -> `ERROR` `event=audit_chain_unverifiable` (+ `key_id`); run failure -> `ERROR` with traceback.
  These use `extra=`, which `JsonLogFormatter` emits; the worker itself uses `logging.basicConfig` (plain text; unchanged, see increment 5).

## 3. Periodic RLS re-check
`recheck_rls(engine)` reuses `rls_role_problems` + `rls_policy_problems`, calls `record_rls_check` (the increment-5 gauges
`aurora_rls_check_ok`, `aurora_rls_check_problems{problem}`) and logs `ERROR` (`event=rls_recheck_problems`, `rls_problems`,
`regression=true` when the previous check was clean; `event=rls_recheck_failed` when the check itself failed -> `check_failed`).
It never raises and never stops the worker (a periodic check must not take the service down; startup remains fail-closed).
Metrics are in the worker process: the API's gauges still show the startup result only.

## 4. `aurora_tool_denials_total{code}`
Hook: `_RoutingSink.emit` in `app/agent_kernel.py` (every event of a guarded run passes it; no aurora change). It counts
`tool.denied` events (code = the event's `reason`, which is the aurora exception code; the guard's manifest/context check emits no
reason -> `tool_not_allowed`) and `injection.blocked` -> `injection_blocked`. Closed set: `tool_blocked`, `kill_switch`,
`tool_definition_changed`, `injection_blocked`, `tool_not_allowed`, anything else `other`. Caveats: `tool_blocked` covers both
"unknown tool" and "not in tenant allow-list" (aurora gives them the same code). The counter lives in the API process that ran
the agent; counted when emitted (not after commit).

## 5. Tests and results
Commands (from `backend/`, `-p no:cacheprovider`; PostgreSQL = disposable PG16 via `TEST_DATABASE_URL`, not printed here):
1. PostgreSQL + SQLite: `pytest tests/test_audit_integrity_increment6.py tests/test_migration_chain.py -q` -> **46 passed, 2 skipped** (12m51s).
   Includes the real tamper test (superuser, `session_replication_role=replica`, rolled-back transaction: legacy chain forged with
   unkeyed recomputation verifies as valid - the old weakness; keyed chain is invalid), the sweep as a NOSUPERUSER NOBYPASSRLS role,
   a real RLS regression (`NO FORCE ROW LEVEL SECURITY`, restored afterwards), and migration upgrade/downgrade round trip incl. 0029.
   The 2 skips are the PostgreSQL-only fixtures on their SQLite parametrization.
2. SQLite only: `pytest tests/test_audit_integrity_increment6.py tests/test_config_security.py -k "not postgres" -q` -> 38 passed.
3. SQLite only, touched/affected files: `pytest tests/test_enterprise_core.py tests/test_enterprise_increment2.py tests/test_increment5_operations.py tests/test_kernel_integration.py tests/test_config_security.py -k "not postgres" -q -rs`
   -> 75 passed, 1 failed, 6 skipped (PG-only). The failure was `test_enterprise_core.py:142` comparing the verify result by exact dict
   equality (new additive `segments` key); the assertion was relaxed to the three original keys (also `test_enterprise_increment2.py:290`,
   which is PostgreSQL-only). Re-run of `tests/test_enterprise_core.py` SQLite after the fix: 18 passed.
Existing-test edits: `tests/test_config_security.py` (production fixture now supplies `audit_hmac_key`), the two assertions above.

## 6. NOT done / limitations
* No external anchoring of head hashes; whole-chain replacement by legacy rows is not detectable (see threat model).
* Legacy history is not re-signed; legacy segments stay unkeyed.
* No compose / env-template / Prometheus rule changes (out of scope): `AUDIT_HMAC_KEY` must be supplied by the deployment; no alert
  rules for the new metrics were written; the worker scrape port must be configured separately.
* No per-org throttle or incremental verification (full chain each sweep).
* Metric counters are process-local; no cross-replica aggregation beyond Prometheus.
* Verified only against the disposable PostgreSQL 16 test server and SQLite, not a production-like HA deployment.
