# 06 - Test and Security Strategy

## 1. Principles

- Targeted tests per change; the full suite only at phase gates and in CI (project rule).
- Fast tier needs no external service (fakes behind ports). Integration tier uses PostgreSQL (and Redis) service containers. Environment tier (Docker sandbox, Temporal, MinIO) is opt-in via markers, run nightly and at phase gates.
- A capability is "verified" (see 05) only with a named test that ran in CI or was re-run with the command recorded.
- Quantity-related features (e.g. line items, budgets multiplied by counts, finance totals): always cover quantity 1, 2, >2, mixed quantities, correct totals, prefilled values, preservation of existing values.

## 2. Test pyramid and markers

| Tier | Marker | Needs | Examples |
|---|---|---|---|
| Unit | (default) | none | policy matrix, state machines (`test_software_run_lifecycle.py`, aurora `_ALLOWED`), contract parsing, hash chain |
| Contract | `contract` | none | golden JSON per contract/event version; OpenAPI snapshot; problem+json shape |
| Integration | `pg` | PostgreSQL | RLS, migrations up/down, outbox, tenant fuzz, authz suite |
| Environment | `env` | Docker/Temporal/MinIO | sandbox real container, workflow replay, object store |
| Chaos/DR | `chaos` | multi-process | kill relay between commit and publish; worker crash mid-run; verifier outage |

Phase 0 action: CI must provide PostgreSQL and fail on skipped `pg` tests (today `backend-tests.yml` has no database service, and `test_migration_chain.py`/`aurora/tests/test_distributed.py` skip without `TEST_DATABASE_URL`).

## 3. Mandatory test suites per capability

1. **Tenant isolation**: for every `/api/v1` route and every tenant table: tenant A cannot read, list, update, delete, or reference tenant B's rows (direct ID, search, cursor tampering, nested references). Runs as the RLS-restricted app role. A deliberately unfiltered query returns zero foreign rows.
2. **Authorization**: table-driven role x permission x scope; every route has a declared permission (enumeration test fails on a route without one); allow and deny decisions are audited.
3. **Idempotency/events**: replay of the same `Idempotency-Key` returns the same result with one side effect; outbox survives crash between commit and relay; consumers dedupe.
4. **Audit**: chain verifies; tampering detected; append-only enforced at DB level.
5. **Agent runtime**: tool gateway deny paths; budget exhaustion; kill switch; autonomy-level enforcement (L0/L1 write attempt denied); contract compat.
6. **Trust plane**: missing/failed/inconclusive/timeout/digest-mismatch/unsigned all deny; verdict veto is not overridable by caller; verifier unavailable denies.
7. **Evolution** (Phase 8): protected-path writes rejected at repo, DB and runtime layers.

## 4. Security strategy

### 4.1 Threat model scope (STRIDE per plane)
Spoofing: OIDC + asymmetric JWT, service principals, mTLS between services (Phase 7). Tampering: hash-chained audit, signed artifacts and policy bundles, append-only evidence. Repudiation: actor-typed audit with trace ids. Information disclosure: RLS, per-tenant object prefixes and vector collections, secret redaction in logs/prompts. DoS: rate limits at gateway, per-tenant quotas, run budgets. Elevation: policy engine on every route/tool, separation of duties, protected paths.

### 4.2 AI-specific
Prompt injection and confused deputy: tool outputs are untrusted data; tools authorize against the run's principal and autonomy level, never against model text. Output validation against schemas. No agent can approve its own work, edit registry/policy/trust roots, access signing keys or deploy (extends `aurora/docs/ARCHITECTURE.md`). Models receive minimum data; PII redaction before external providers; per-tenant provider allow-list.

### 4.3 Supply chain
Pin base images by digest; `pip-audit`/`npm audit` in CI (`security-audit.yml` exists; verify its scope); SBOM per build; Cosign signing and verification at admission (Phase 7); dependency pinning with hashes for production images.

### 4.4 Secrets and keys
No default secrets in production (existing `validate_production_settings` is the model; extend to every new secret). Vault/KMS in Phase 7; JWT signing keys asymmetric with rotation; MFA encryption key rotation plan (Fernet MultiFernet).

### 4.5 SOC safeguards (Phase 6)
Defensive only; actions require reference to a signed authorization for a registered asset with scope and time window; the gateway rejects anything else; no offensive tool classes in registry.

## 5. CI gates

| Gate | Blocks merge |
|---|---|
| Lint + type check (ruff, mypy) on new modules | yes |
| Import-linter contracts (02 sec. 3) | yes |
| Unit + contract tests | yes |
| `pg` tests with PostgreSQL service | yes |
| OpenAPI snapshot drift | yes unless reviewed |
| Dependency and secret scan | yes on high/critical |
| `env`/`chaos` tiers | nightly + phase gate |
| Protected-path CODEOWNERS (trust roots, policies, verifier, CI workflows) | yes, human review |

## 6. Phase security reviews
At each phase exit: threat-model delta, abuse-case tests added, an independent review by Agent 4 / a human reviewer who did not write the code, results recorded as evidence. Open critical/high findings block phase acceptance.

## 7. Known weaknesses of the current test base
- Backend API tests import `app.api`, which constructs a PostgreSQL engine at import time (`backend/app/db.py`); without `psycopg` and a DB nothing under `tests/` that imports the app can run.
- `test_authz_integration.py` fixture uses SQLite-era engine arguments against a PostgreSQL URL (suspect, 00 sec. 4.3).
- Aurora distributed tests are skipped without a database; HA/DR have no executed tests.
- No coverage measurement is configured.
