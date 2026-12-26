# Increment 10c - ownership / race hardening (members routes)

Scope (user-approved only): BC-4 (one owner enforced by the DB), BC-5 (row locks + re-check), BC-6 (IntegrityError -> 409).
Design reference: `LEGACY_MEMBERS_DESIGN_INCREMENT_10.md` (Decisions Q4, risks R1-R6, BC-4/5/6, test plan d and g).

## What changed
* `alembic/versions/0036_memberships_one_owner.py` (down_revision `0035_memberships_rls`): pre-flight + partial unique index
  `uq_memberships_one_owner ON memberships(company_id) WHERE role='owner'` (PostgreSQL and SQLite). Downgrade drops it.
* `app/models.py`: the same index declared in `Membership.__table_args__` (`postgresql_where` / `sqlite_where`) so the SQLite test
  schema (`Base.metadata.create_all`) and fresh PostgreSQL databases get it. NOTE: migration 0001 builds the schema with
  `Base.metadata.create_all`, so a fresh DB already has the index at 0001; 0036 therefore creates it only if absent (the pre-flight
  always runs). Legacy DBs get it from 0036.
* `app/api.py`:
  * helpers `_lock_company`, `_lock_memberships` (FOR UPDATE + `populate_existing`, ordered by id), constants `MEMBER_CONFLICT`, `OWNER_CONFLICT`.
  * `transfer_company_ownership`: company lock first, then actor+target memberships re-read under FOR UPDATE (fixes the stale read:
    the owner check now sees committed state), then both user rows locked in ascending id order; old owner demoted and **flushed
    before** the new owner is promoted (the unique index never sees two owners in a transaction); commit `IntegrityError` -> 409.
  * `change_role`, `remove_member`, `change_member_status`: company lock -> target membership FOR UPDATE (-> target user FOR UPDATE
    in status), then the existing `role == owner` check runs on the locked/refreshed row. `change_role` commit `IntegrityError` -> 409.
  * `add_member`: user + membership insert inside a SAVEPOINT (`begin_nested`); `IntegrityError` (concurrent duplicate e-mail or
    membership) -> rollback + 409 `المستخدم عضو بالفعل` (same text as the existing duplicate answer). The password hash is computed
    before the savepoint (no behaviour change).
* `tests/test_members_ownership_increment10c.py` (new).

## Lock order (everywhere)
`companies` row -> `memberships` rows (ascending id) -> `users` rows (ascending id). Transfer locks actor+target users together in
id order: two opposite-direction transfers (X owner of A -> Y, Y owner of B -> X) would otherwise lock the two user rows in
opposite orders and deadlock at the `token_version` UPDATE. `add_member` takes no company lock (it never touches an owner row; the
unique constraints + savepoint arbitrate). On SQLite `with_for_update` is a no-op.

## Migration 0036 and pre-flight
Pre-flight: `companies LEFT JOIN memberships(role='owner') GROUP BY company HAVING count <> 1`; if any row, the migration raises
`RuntimeError` listing `company_id=<id> (owners=<n>)` for every offending company. No auto-fix, nothing applied (verified: index absent,
data untouched). Fix by hand and re-run. A company with 0 owners cannot arise from any app path (create_company, bootstrap and transfer
all keep exactly one; owners cannot be demoted/removed/suspended), but user deletion cascades memberships, so 0 owners is possible by
direct SQL/user-deletion and the index does not forbid it ("at most one" is DB-enforced, "at least one" stays an app invariant).
Transient violations checked: `create_company` and `bootstrap` insert one owner; the only multi-owner window was transfer (fixed by flush order).

## Behavioural differences
Only under races: second concurrent transfer by the same owner -> 403 (stale role) instead of producing two owners; lost-update
cases in role/remove/status now answer 403/404 as if serialized; concurrent duplicate add -> 409 `المستخدم عضو بالفعل` instead of 500;
a DB unique-owner rejection on role/transfer commit -> 409 `تعذر إتمام العملية بسبب تعارض متزامن؛ يجب أن يكون للشركة مالك واحد فقط. أعد المحاولة`
(defence in depth; unreachable in normal flow). A request that loses the race after the winner bumped the actor's `token_version` can
see 401 from the auth layer (existing behaviour). All other status codes, Arabic details and bodies are unchanged.

## Still open (not implemented, not approved)
BC-3 unified 404s / user-id oracles; BC-8 session revocation / fan-out on transfer (open Q5); 10d per-organization suspension (BC-2);
10e invitations (BC-1); BC-7 step-up, BC-9 chained member events, BC-10; strict RLS; frontend changes.

## Tests
Approach: concurrency drives the real HTTP routes from threads sharing one `TestClient` (requests run in the Starlette threadpool,
each with its own SQLAlchemy session/connection from the PG engine); a `threading.Barrier` releases them together and every wait has a
timeout (`future.result(timeout=90)`) so a deadlock fails instead of hanging. Concurrency tests are PostgreSQL-only (skipped on SQLite).

### Commands and results (real, 2026-12-16)
SQLite (`TEST_DATABASE_URL`/`DATABASE_URL` unset), from `backend/`:
`python -m pytest tests/test_members_ownership_increment10c.py tests/test_legacy_members_rls_increment10.py tests/test_migration_chain.py tests/test_authz_integration.py -q -rs`
-> **16 passed, 55 skipped (all skips are PostgreSQL-only or the `[postgres]` parametrisation), 0 failed.**

PostgreSQL 16 (aurora-test-pg, localhost:55432), `-k "postgres or pg or migration"` on `tests/test_members_ownership_increment10c.py`
(run before the network outage): **13 passed** (invariants x6 incl. direct-SQL second owner rejected, concurrent same-owner transfers
(3 rounds), transfer vs role/remove/status, concurrent add_member same e-mail (3 rounds), opposite-direction transfers + status,
0036 clean DB), then the pre-flight test (0-owner and 2-owner companies fail the migration listing their ids; clean data applies;
second owner rejected; downgrade drops the index; upgrade head) after a seed-SQL fix: **1 passed**. No deadlock/hang in any of them.

NOT verified in a final run: the PostgreSQL regression set (`test_legacy_members_rls_increment10.py` PG params,
`test_migration_chain.py::test_fresh_postgresql_database_upgrades_to_head`, `test_authz_integration.py` PG tests) against the final code.
A combined PG rerun finished with `19 passed, 8 skipped, 44 errors` (all errors in fixtures, i.e. the scratch-DB/pg_engine setup), and
subsequent reruns hung: at that point the test PG container stopped answering (`docker exec aurora-test-pg ...` and direct connections
timed out). The container was not touched (not stopped/recreated). These PG regression runs must be repeated once the container responds.

### Intermittent "hang" on PostgreSQL: investigation (2026-12-17)
Verdict: neither an application bug nor a thread/session leak; the test PG container has very slow disk I/O, and the file is long.
* Evidence: while the file ran, `pg_stat_activity` snapshots (every 4 min via `docker exec ... psql`) showed only `TRUNCATE ...`
  (the `pg_engine` fixture's per-test cleanup of ~80 tables) and `COMMIT` waiting on `IO / DataFileImmediateSync` and `WALSync`
  for 7-85 s, and an autovacuum on `WALWrite`; no backend waiting on a lock (`wait_event_type=Lock`), no idle-in-transaction
  backend, no lock cycle. `--durations` showed single fixture setups of 50-125 s and the two scratch-DB migration tests 98-179 s.
  A full file therefore takes 15-19 min; the lead's `timeout 1500` plus a loaded host (other agents running) cuts it off. The
  session-scoped scratch-DB drop happens only at session end, not at the postgres->sqlite param switch.
* App paths re-reviewed for a lock wait that could never end: the tenant dependency appends the chain event (company row FOR NO KEY
  UPDATE) and COMMITS before the handler runs, so it holds nothing while the handler takes company FOR UPDATE; lock order is
  company -> memberships -> users everywhere; user rows of a transfer are locked together in id order; PostgreSQL would also abort any
  real deadlock after 1 s with an error rather than hang. No Python-level lock is held across a DB wait. No app change was needed.
* Harness hardening (tests only): concurrency tests now set `lock_timeout=30s` and `idle_in_transaction_session_timeout=120s` on the
  scratch DB (`need_pg`, pool disposed so no old connection survives) so a genuinely stuck lock wait fails fast instead of hanging;
  `run_parallel` already bounds waits (`result(timeout=90)`, `shutdown(wait=False, cancel_futures=True)`). A first attempt that also set
  `statement_timeout=60s` was dropped: it cancelled the slow fixture TRUNCATE (error at setup), proving the slowness is I/O.
* Three consecutive PostgreSQL runs (env.sh sourced, `timeout 1500`, `-o faulthandler_timeout=600`), each
  `pytest tests/test_members_ownership_increment10c.py -v`: run 1 = 20 passed, 6 skipped, 0 failed (918.8 s); run 2 = 20 passed,
  6 skipped, 0 failed (955.8 s); run 3 = 20 passed, 6 skipped, 0 failed (1141.5 s). The 6 skips are the SQLite parametrisations of
  the PG-only concurrency tests. The hang itself did not reproduce.
