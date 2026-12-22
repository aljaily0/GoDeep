# Increment 4-6 review: backend fixes

Source: `docs/03-validation/increment-reviews/INCREMENT_4_6_REVIEW.md`. Scope here: findings whose fix lives in `backend/`. Non-backend
findings (V6-03, 04, 08, 09, 10, 16, 17, 24 and compose/alerts parts) are handled elsewhere. Tests: `tests/test_review_4_6_backend.py`.
Migrations: `0031_audit_head_seal`, `0032_kill_switch_policy_split`.

## Status per finding
| Id | Status |
|---|---|
| V6-01 | fixed (sealed head + keyed-since floor; see design and the residual below) |
| V6-02 | fixed for tail truncation / head rewrite; whole-chain deletion is detectable only externally (anchor metrics + log digest added) |
| V6-05 | fixed |
| V6-06 | fixed (migration 0032) |
| V6-07 | partially: strict fail-closed policy on `kernel_tenant_allowlists`; global flip deferred (staged plan below) |
| V6-11 | fixed |
| V6-12 | fixed |
| V6-13 | partially: key order is enforced inside the chain; a stolen retired key is still able to re-sign a tail that is consistent with an older head (see below) |
| V6-14 | fixed (previous/changed are now true under concurrency). The tool-call TOCTOU is inherent and unchanged |
| V6-15 | deferred: documented behaviour (`persistence: process_memory`), needs a deployment decision, not a code defect |
| V6-18 | partially: password kept out of the log when the provisioning role is superuser; SCRAM-verifier input added; the statement text is unavoidably visible in `pg_stat_activity` while it runs if a clear password is used |
| V6-19, 20, 21, 22 (info) | no code change. V6-21: the head keeps UPDATE for the app role by design; it is now harmless because the head is MAC-sealed. V6-22: the `ENVIRONMENT` inconsistency is not changed (config semantics) |
| V6-23 | no change; the two new gauges have no labels |

## V6-01 / V6-02 design
Rejected option (a-env) a global `AUDIT_KEYED_SINCE` setting: the floor is per organization (an org's chain starts at different
times), and an operator-edited env value cannot track it. Chosen: a **MAC-sealed head** that carries the floor.

* `enterprise_audit_heads` gets `head_key_id`, `head_mac`, `keyed_since_seq` (migration 0031, nullable).
* On every append while a key is configured: `head_mac = HMAC(key, {kind, v, organization_id, seq, event_hash, hash_key_id,
  keyed_since_seq})`. `keyed_since_seq` is set once, at the first keyed append, and carried on.
* Verification: the head is read first; if sealed, its MAC must verify (else `head_mac_invalid`; unknown key id: `key_unavailable`). Every
  event with `seq >= keyed_since_seq` must be keyed (`downgrade`). Head seq/hash must equal the recomputed tail (`head_mismatch`).
  A head WITHOUT a seal is invalid (`head_unsealed`) when sealing is required: `AUDIT_REQUIRE_SEALED_HEADS` (true/false) or, when unset,
  in every strict environment (anything except test/development/dev/local, same rule as the RLS startup check).
* Why a DB-only attacker fails: case A (rewrite all rows as legacy, recompute SHA-256, fix the head hash) invalidates the head MAC
  (the hash is in it) and, if the MAC is left, the floor rejects legacy rows; if the attacker NULLs the seal columns, the head is unsealed and
  strict mode rejects it. Tail truncation + head rewrite: head MAC invalid. A keyed row also binds all earlier rows through `prev_hash`.
  Tested on PostgreSQL and SQLite (`test_v601_*`, `test_v602_*`), as a superuser with the append-only trigger bypassed.
* Residual (documented, not detectable without an external anchor): (1) replaying an OLDER genuine (events, head) pair after
  truncation (rollback); (2) deleting every event AND the head of an org; (3) in NON-strict environments an attacker who strips the seal
  on a legacy-or-keyed chain passes (strict mode closes it); (4) anyone holding the key.
* External anchor: each integrity sweep exports `aurora_audit_chain_events` (sum of last seq over orgs, must never decrease) and
  `aurora_audit_chain_orgs_with_events`, and logs `event=audit_chain_anchor` with `anchor` (SHA-256 over all `org:last_seq:last_hash`
  of valid chains), `events_total`. Ship that log line / metric to storage the DB admin cannot rewrite; alert on a decrease or on a
  changed anchor that is not explained by new events (`test_v602_whole_chain_deletion_*`).
* Verification now returns also `sealed`, `keyed_since_seq`, `last_seq`, `last_hash`.

### Upgrade steps for existing deployments
1. Deploy code, run `alembic upgrade head` (owner role). Heads stay unsealed (NULL); nothing is rewritten.
2. Chains that are keyed (increment 6) or get new keyed events: the next keyed append seals the head automatically (floor = that
   event's seq; the earlier keyed rows stay bound through `prev_hash`). Existing legacy-only chains stay forgeable until sealed.
3. Run once, with `AUDIT_HMAC_KEY` set, as the app or owner role: `python -m app.audit_seal` (or `--org N`). It verifies each chain
   (sealing not required), refuses to seal an invalid chain, and seals with floor = first keyed seq or, for legacy-only chains, `head.seq + 1`
   (every future event must be keyed). Idempotent. Do not schedule it: it would bless a chain forged before the run.
4. Until step 3 is done, production (strict) verification reports `head_unsealed` (counted as `invalid` by the sweep) for orgs whose
   head is not sealed yet and which saw no keyed append; set `AUDIT_REQUIRE_SEALED_HEADS=false` temporarily during the rollout if needed.
5. Rolling deploy: all replicas must know the same key ids before sealing (head key id must exist in the ring, else `key_unavailable`).
6. Downgrade of 0031 drops the three columns (seals lost, chain intact).

## V6-13
Inside a chain a key id may appear again only contiguously; an older key after a newer one gives `key_regression`; the head's key
id must equal the last event's key id. NOT enforced: an attacker with a retired key and the ability to truncate back to before
the rotation and re-seal with that key produces a consistent chain. That needs rotation boundaries in config (not implemented); remove retired
keys from `AUDIT_HMAC_PREVIOUS_KEYS` only after the events they signed are archived.

## V6-05
`_is_transient_publish_error`: every redis-py `RedisError` is transient (MRO-name match, no import) except payload errors: exact `DataError`,
`ResponseError`, `InvalidResponse`, and any non-redis exception. Covers Sentinel `MasterNotFoundError`, `AuthenticationError`, `NoPermissionError`,
`OutOfMemoryError`, ReadOnly/BusyLoading/Cluster errors. Tests parametrised per class, and a relay run of 8 failures per class that leaves
`attempts == 0` and no dead letter.

## V6-06 / V6-07
Migration 0032. `kernel_kill_switches`: SELECT policy `tenant_isolation` (global rows readable by all); separate INSERT/UPDATE/DELETE policies:
unscoped (system) unchanged, tenant-scoped sessions only on `scope='tenant' AND tenant_id = own org`, so deleting or relabelling the global row and moving a
row between tenants all fail (tested as a NOSUPERUSER NOBYPASSRLS role). Policy name `tenant_isolation` is kept for `rls_policy_problems`.
V6-07 (partial): `kernel_tenant_allowlists` is strict (unset org = no rows, writes rejected); all its accesses are already scoped.
Why not more: `metrics.py` gauges, the outbox relay, integrity jobs, workers and the legacy routes (increment 7) deliberately run unscoped.
Staged plan: (1) add an explicit `app.rls_system='on'` GUC set only by the relay/worker/metrics sessions (one helper next to `set_rls_org`);
(2) migrate every table's policy to `org matches OR rls_system='on'` table by table, starting with the tables that have no unscoped reader
(`enterprise_approvals`, `idempotency_records`, `tasks`, `kernel_agent_executions`) with a PG test per table as the app role;
(3) after legacy routes all call `set_rls_org` (increment 7), flip audit/outbox tables; (4) extend `rls_policy_problems` to compare policy text.
Legacy tables without RLS (`customers`, ...) are unchanged.

## V6-11, V6-12, V6-14
* V6-11: hashes are validated as lowercase hex-64 and compared as bytes in constant time; bad data gives `valid:false` (`malformed_hash`), never an exception. Same for the head MAC.
* V6-12: head first, then only `seq <= head.seq`; events beyond are re-checked once the head is re-read; if the head moved the run restarts (max 3). Events beyond an unmoved head are still `head_mismatch`.
* V6-14: `write_tenant_kill` inserts-if-absent (off), `SELECT ... FOR UPDATE`, reads previous, updates. Concurrent PUTs serialise; the PG test proves the second sees the first one's committed state. Side effect: a PUT `false` on a tenant creates an `active=false` row.

## V6-18
`db/provision_app_role.sql`: sets `log_statement='none'` and `log_min_error_statement='panic'` for the session when the role is a superuser (those settings are
superuser-only); optional `AURORA_APP_DB_PASSWORD_SCRAM` (a `SCRAM-SHA-256$...` verifier) replaces the clear password in the ALTER ROLE text. Not executed
in this environment (no `psql` available): syntax reviewed only.

## Coordinator follow-ups
* V6-18: `db/scram_verifier.py` (copy of the ha helper, stdlib) generates the verifier for `AURORA_APP_DB_PASSWORD_SCRAM`; header of `provision_app_role.sql` points to it.
* V6-03 (backend part): `integrity_job_problems()` in `app/config.py`; `distributed_worker.start_integrity_jobs()` raises in strict environments when
  `AUDIT_VERIFY_INTERVAL_SECONDS` or `RLS_RECHECK_INTERVAL_SECONDS` is 0. Not put into `validate_production_settings` (the API process shares it and does not run the jobs).
  New gauge `aurora_rls_check_last_run_timestamp_seconds`, set by every `record_rls_check` (startup and periodic; any outcome). Alert on staleness vs the interval.
* V6-16: optional `METRICS_BEARER_TOKEN` (default empty = open, so `backend:8000/metrics` scraping keeps working). When set, `/metrics` needs `Authorization: Bearer <token>` (401 otherwise). A separate port was not
  chosen: the worker already has its own port (`AURORA_WORKER_METRICS_PORT`) and a second listener in the API process adds deployment surface.

## Tests (from `backend/`, `-p no:cacheprovider`)
1. PostgreSQL 16 (`TEST_DATABASE_URL`, `TEST_REDIS_URL` set) + SQLite: `pytest tests/test_review_4_6_backend.py tests/test_migration_chain.py -q -rs` -> **53 passed, 3 skipped** (20m54s). Skips = PG-only tests on the SQLite parametrisation. This run
   predates the follow-up tests (v603/v616/v618), which were then run on SQLite only (they need no PostgreSQL): `-k "v603 or v616 or v618"` -> passed (2+ the metrics/scram ones: 6 passed in the combined `-k "v603 or v616 or v618 or rls or metrics"` run, after fixing a test bug, v603 re-run: 2 passed).
2. SQLite, existing files: `pytest tests/test_audit_integrity_increment6.py tests/test_increment4_findings.py tests/test_increment5_operations.py tests/test_enterprise_core.py tests/test_persistence_increment4.py tests/test_enterprise_increment2.py tests/test_config_security.py -k "not postgres"` -> 109 passed, 20 skipped, 6 errors (all `caplog` fixture missing because I ran with `-p no:logging`; those 6 re-run normally: 5 passed, 1 failed on exact-dict equality of the sweep result, test updated to compare the original four keys (the sweep result gained `anchor`/`events_total`); re-run of `-k sweep`: 3 passed).
3. Existing tests edited: `tests/test_audit_integrity_increment6.py` (two assertions, additive result keys).
Not re-run after the final small edits (follow-up commit only touched config/metrics/api/worker): the PostgreSQL run of the new file and the full SQLite batch of existing files.
Not verified: `provision_app_role.sql` (no psql here), real Sentinel failover.
