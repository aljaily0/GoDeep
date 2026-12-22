# Audit chain hardening: key rotation boundaries (V6-13) and external anchoring

Scope: review finding V6-13 (`docs/03-validation/increment-reviews/INCREMENT_4_6_REVIEW.md`: a retired key can re-sign the tail) and the
residual V6-02 gap (truncation/rewrite by someone who holds the signing keys cannot be seen from inside the database).
Builds on `AUDIT_INTEGRITY_INCREMENT_6.md` and `REVIEW_4_6_FIXES_BACKEND.md`.

## 1. Threat model
Attacker: write access to the audit tables (and possibly the application host), holding a RETIRED audit key (kept in
`AUDIT_HMAC_PREVIOUS_KEYS`) and, in the stronger case, the CURRENT audit key. Not in scope: an attacker who can also write
the anchor store or hold `AUDIT_ANCHOR_KEY`.

| Attack | Before | Now |
| --- | --- | --- |
| Truncate the tail, append rows and re-seal the head with a retired key | accepted (only key order inside the surviving rows was checked) | `boundary_mismatch` / `boundary_beyond_head` (the newer key's signed boundary no longer matches the chain) |
| Same, and also delete the newer key's boundary row | n/a | caught by `boundary_missing` in strict environments (every keyed key id needs a boundary) only for the deleted key; completely caught by anchors (below) once an anchor covers the cut region |
| Forge/move a boundary without the newer key | n/a | `boundary_invalid` (boundary MAC is made with that boundary's own key) |
| Truncate / rewrite the chain and re-seal with the live key | undetectable | `truncated_below_anchor` / `rewritten_below_anchor` for everything at or below the latest anchor |
| Edit or replace an anchor | n/a | `anchor_signature_invalid` (separate anchoring key); unreadable files fail closed (`anchor_unreadable`) |
| Delete ALL anchors of an org | n/a | NOT detected by the chain (the sink must be append-only / retention protected; `AuroraAuditAnchorStale` only covers failing writes) |

## 2. Design
### 2.1 Key order = persisted rotation boundaries (V6-13)
Table `enterprise_audit_key_boundaries(organization_id, key_id, from_seq, mac, created_at)`, PK (org, key id), migration
`0037_audit_key_boundaries` (RLS `tenant_isolation` like the other audit tables; guarded for `create_all` databases;
reversible). `append_audit_event` writes the row, in the same transaction and under the same per-org lock, the first time
a key signs an organization's chain (also the first keyed append after sealing a legacy-only chain). `mac` =
HMAC(key `key_id`, canonical{kind, v, organization_id, key_id, from_seq}) - made with the key that BEGINS at `from_seq`, so
an attacker holding only older keys cannot create, move or edit the boundary of a newer key.

`verify_audit_chain` (after the existing checks, including the in-chain `key_regression` rule and the head seal) compares
the boundaries with the first row each key signed:
`key_unavailable` (boundary key not in the ring), `boundary_invalid` (MAC), `boundary_beyond_head` (`from_seq` > chain
length = truncation), `boundary_mismatch` (`from_seq` is not the first row of that key), and, when required,
`boundary_missing` (a keyed key id has no boundary).
`AUDIT_REQUIRE_KEY_BOUNDARIES`: unset = required in strict environments (same rule as `AUDIT_REQUIRE_SEALED_HEADS`), off in
`test/development/dev/local`. Boundary rows are only authenticated, not append-only: deleting one is only fully covered by
anchors (see the table). Key order is therefore not config-ordered; it is whatever was recorded when each key first signed.

### 2.2 External anchoring (`app/audit_anchor.py`)
* Port `AuditAnchorSink`: `publish(anchor) -> "written"|"exists"|"sent"` and `read_latest(org, limit) -> list | None`.
* Anchor document: `{kind: "audit-anchor", v: 1, organization_id, seq, head_hash, head_mac, head_key_id, anchored_at,
  anchor_key_id, sig}`; `sig` = HMAC-SHA256 (`AUDIT_ANCHOR_KEY`, a key SEPARATE from `AUDIT_HMAC_KEY`) over the canonical JSON
  of everything else. No key material is stored or logged.
* `FileAnchorSink(AUDIT_ANCHOR_DIR)`: one file `org-<id>/<seq:012d>.json` per anchor. Written to a temp file, fsync'ed and
  linked into place with `os.link` (fails if the name exists = write-once), then made read-only. A second publish of the same
  (org, seq) is a no-op if the head hash is identical and an `AnchorConflict` (a rewrite!) otherwise. Write-once is enforced
  by this process only: the directory must be an object-store mount with retention/WORM, or a volume the database host and
  database-side attackers cannot modify, for the anchors to mean anything.
* `WebhookAnchorSink(AUDIT_ANCHOR_WEBHOOK_URL)`: optional, publish-only (cannot be read back, so it never replaces the file
  sink for verification). Disabled when the URL is empty; no redirects followed; any non-2xx / network error = failure.
* `MultiAnchorSink` publishes to every configured sink (all attempted; any failure raises) and reads from the first readable.
* Job `anchor_all_audit_heads` (worker, `app/integrity_jobs.py`, env `AUDIT_ANCHOR_INTERVAL_SECONDS`, 0 = off): per
  organization, in its own RLS-scoped session: verify the chain AND compare it with the existing anchors; only a valid chain
  whose head is newer than its latest anchor is anchored (a forged head is never blessed). Idempotent per head.
* Verification: `verify_against_anchors` / the audit sweep (`verify_all_audit_chains`, runs automatically when a sink is
  configured) compare the newest 50 anchors (`VERIFY_LAST_ANCHORS`) with the chain: chain shorter than an anchored seq =
  `truncated_below_anchor`; different hash at an anchored seq = `rewritten_below_anchor`; bad/foreign/unknown-key anchor
  = `anchor_*`. The sweep reports these as invalid (page-level `AuroraAuditChainInvalid`); unreadable anchors / missing
  anchor key count as unverifiable. The manual API endpoint `.../audit-events/verify` is NOT changed (it does not read the
  anchor store).
* Residual window: events after the latest anchor can still be cut by a keyed attacker; the window is
  `AUDIT_ANCHOR_INTERVAL_SECONDS`.

### 2.3 Metrics and alerts
`aurora_audit_anchor_last_success_timestamp_seconds` (advances only when a sweep had zero failures),
`aurora_audit_anchor_failures_total{reason}` (`sink_error`, `chain_invalid`, `anchor_conflict`, `db_error`, `config`),
`aurora_audit_anchors_published_total`. Rules `AuroraAuditAnchorFailing` and `AuroraAuditAnchorStale` (threshold assumes a
900 s interval) added to `observability/prometheus/rules/aurora-domain-alerts.yml` (group `aurora_domain_integrity`) with
promtool cases in `observability/prometheus/tests/aurora-domain-alerts-tests.yml`.

### 2.4 Configuration (see `backend/.env.example`)
| Variable | Default | Meaning |
| --- | --- | --- |
| `AUDIT_REQUIRE_KEY_BOUNDARIES` | unset (strict envs on) | every keyed key id needs a signed boundary |
| `AUDIT_ANCHOR_INTERVAL_SECONDS` | 0 | anchoring period; 0 = off; REQUIRED > 0 in strict environments |
| `AUDIT_ANCHOR_DIR` | empty | write-once file sink root (required in strict envs: anchors must be readable) |
| `AUDIT_ANCHOR_KEY` / `_KEY_ID` / `_PREVIOUS_KEYS` | empty / `a1` / empty | anchor signing key (>= 32 chars in strict envs, different from `AUDIT_HMAC_KEY`, `JWT_SECRET`, `BOOTSTRAP_TOKEN`); rotation like the audit key |
| `AUDIT_ANCHOR_WEBHOOK_URL` / `_TIMEOUT_SECONDS` | empty / 5 | optional publish-only HTTP adapter (https in strict envs) |

Strict-environment checks (`app.config.audit_anchor_problems`, evaluated in `distributed_worker.start_integrity_jobs` next to
`integrity_job_problems`): the worker refuses to start with a message listing every problem. In relaxed environments the
checks only apply once the interval is > 0. An inconsistent configuration seen by the sweep (sink without key) makes the sweep
report "unverifiable" (never valid); the anchor job reports `config`.

IMPORTANT for deployments: `docker-compose.yml` / `docker-compose.app-ha.yml` (worker) do not yet pass any `AUDIT_ANCHOR_*`
variable. With `ENVIRONMENT=production` the worker now refuses to start until `AUDIT_ANCHOR_INTERVAL_SECONDS`,
`AUDIT_ANCHOR_DIR` (a mounted volume) and `AUDIT_ANCHOR_KEY` are provided. They were not edited here (other agents own `ha/`
and the compose files).

## 3. Upgrade steps for existing chains
1. Deploy code and run `alembic upgrade head` (0037 creates the empty table; existing rows are untouched and stay valid).
2. Existing chains have no boundary rows. In relaxed environments verification still passes. Before strict mode
   (`AUDIT_REQUIRE_KEY_BOUNDARIES`, or any strict `ENVIRONMENT`) is effective, run `python -m app.audit_seal` once (owner/app
   role, `AUDIT_HMAC_KEY` and all previous keys configured): for every organization it verifies the chain (boundaries not
   required), seals unsealed heads as before, and now also writes the missing boundaries from the verified chain (the first
   row of each key id). Idempotent; output reports `boundaries_written`. Do not schedule it (it blesses the chain as it is).
   Rows signed under older keys stay valid up to their boundary.
3. Rotate keys as before (new key + new id, old one appended to `AUDIT_HMAC_PREVIOUS_KEYS`); the first append with the new key
   records its boundary automatically.
4. Configure the anchor sink, key and interval, start the worker; run `anchor_all_audit_heads` (the worker does at start) and
   check `aurora_audit_anchor_last_success_timestamp_seconds`.
5. Rollback: `alembic downgrade 0036_memberships_one_owner` drops the table; the code then must be rolled back too.

## 4. Tests
`backend/tests/test_audit_anchoring_v613.py` (SQLite + PostgreSQL via the `env` fixture; config/adapter tests run once):
V6-13 attack (truncate + re-sign with the retired key, three shapes) detected; legitimate rotation (k1 -> k2 -> k3) verifies;
boundary forgery detected; deleted boundary (strict mode and anchors); upgrade path (no boundaries stays valid, strict ->
`boundary_missing`, `audit_seal` backfills, idempotent; rotation after upgrade); legacy-then-keyed seal; anchoring job writes
signed read-only write-once anchors and is idempotent; truncation and rewrite below the last anchor with a keyed attacker;
tampered/unreadable/foreign anchors; sweep reports anchor violation and the job refuses to anchor a forged chain; sink
failure -> metric + log + success gauge not advanced; no configuration -> `config` failure; inconsistent config -> sweep
"unverifiable"; webhook adapter (success, HTTP error, network error, disabled by default); multi-sink; strict/relaxed config
checks; worker refuses to start; scheduler wiring.

Commands (from `backend/`, venv `..\.venv`; PostgreSQL = disposable test server via `TEST_DATABASE_URL`, scratch database per session, migrated to head including 0037):
* `python -m pytest tests/test_audit_anchoring_v613.py -q -rs` with `TEST_DATABASE_URL` UNSET (SQLite): 25 passed, 16 skipped (the PostgreSQL parametrisations).
* Same file with `TEST_DATABASE_URL` set, `-k postgres`: 16 passed (25 deselected). Together all 41 collected tests pass.
* Existing audit tests re-run after the change: `python -m pytest tests/test_audit_integrity_increment6.py tests/test_review_4_6_backend.py -q -rs`, SQLite: 62 passed, 38 skipped; with `TEST_DATABASE_URL` set and `tests/test_migration_chain.py` added (single head, upgrade/downgrade chain): 99 passed, 5 skipped (the 5 skips need a PostgreSQL role setup the test server run did not provide).
* promtool: `promtool test rules observability/prometheus/tests/aurora-domain-alerts-tests.yml` (run with the `prom/prometheus:v2.55.1` image): SUCCESS.
Note: on the authoring host the PostgreSQL runs were very slow (alembic upgrade of a scratch DB exceeded the 300 s subprocess timeout in `tests/conftest.py` under load); the runs above used a local, untracked pytest plugin that only raises that timeout. No tracked test infrastructure was changed. The whole test suite was NOT run.

## 5. Not done / limits
* No real external WORM store integration (S3 Object Lock, Azure immutable blob, etc.). `FileAnchorSink` relies on the
  deployment mounting such storage; the sink does not verify that the directory is actually immutable. The webhook adapter
  is a transport only, with no receiver in this repo.
* Deleting every anchor of an org (or the whole directory) is not detected by the database chain; storage-side retention is
  required. The alert `AuroraAuditAnchorStale` only fires when the job stops succeeding.
* Boundary rows are authenticated but not append-only; a deleted boundary is covered by strict `boundary_missing` for its key
  and by anchors, not by the chain alone.
* Anchors are verified in the worker sweep only; the tenant API verify endpoint does not read the anchor store.
* Events after the latest anchor can be cut/rewritten by an attacker holding the live key (window = anchor interval).
* The anchor job re-verifies every chain each interval (same cost as the audit sweep); schedule both at the same period.
* Compose files were not updated with the `AUDIT_ANCHOR_*` variables (see 2.4). promtool cases were added and passed (section 4).

## Deployment wiring (lead, 2026-12-17)

`docker-compose.yml` and `docker-compose.app-ha.yml` now pass `AUDIT_ANCHOR_INTERVAL_SECONDS` (default 900, matching the alert thresholds), `AUDIT_ANCHOR_DIR=/audit-anchors`, `AUDIT_ANCHOR_KEY` (required: compose refuses to start without it), `AUDIT_ANCHOR_KEY_ID` and `AUDIT_ANCHOR_PREVIOUS_KEYS` to `distributed-worker` and mount a dedicated `audit_anchors` volume; `backend/Dockerfile` creates `/audit-anchors` owned by the non-root `app` user so the volume is writable. In production, back that volume with retention-protected storage the database host cannot modify. Verified: `docker compose config -q` rc=0 for all three compose files with placeholder env (and a clear error when `AUDIT_ANCHOR_KEY` is unset).
