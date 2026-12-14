# 02 - Target Architecture

## 1. Principles

1. Modular monolith first (ADR-0001). One deployable API process + separate worker processes from the same codebase; modules communicate only through declared interfaces and versioned events.
2. Tenant isolation is defense in depth: application tenant context + PostgreSQL RLS (ADR-0002).
3. The Trust & Verification plane is independent, can veto, and fails closed (ADR-0006). It has its own module boundary, its own DB role/schema, and in later phases its own deployable.
4. Autonomy is explicit and policy-bound, L0-L4, default L1-L2 (ADR-0007).
5. Incremental migration: no big-bang move of `backend/` or `aurora/` (ADR-0008).

## 2. Planes and what they own

| Plane | Responsibility | Primary modules |
|---|---|---|
| Enterprise Command | Human-facing portfolio, approvals inbox, autonomy console, kill switch | `frontend/`, `command` API facade |
| Control | Identity, tenancy, policy decision, tasks, projects, registry, approvals, audit, API gateway/edge | `identity`, `tenancy`, `policy`, `audit`, `tasks`, `registry`, `approvals`, `gateway` |
| Intelligence | Model gateway, prompts, memory/RAG, evals | `intelligence` (LiteLLM, Qdrant adapters) |
| Execution | Agent runtime, tool gateway, sandbox, workflows | `runtime`, `workflow`, `tools`, `sandbox` |
| Data | PostgreSQL, Redis, object store, vector store, outbox/event bus | `platform.db`, `events`, `artifacts` |
| Trust & Verification | Independent verification, evidence, veto, signing/provenance, trust-root registry | `trust` (from `aurora/tvcp.py`, `verification.py`, `execution.py` approval gate, `release.py`) |
| Deployment/Runtime | Build, sign, promote, canary, rollback, infra | `deploy` + `infra/` |

## 3. Module boundaries inside the monolith

Reference layout (target; reached incrementally):

```
platform/                      (single Python distribution: "aurora_platform")
  api/            v1 routers only; no business logic; maps domain errors -> RFC 9457
  modules/
    identity/     users, sessions, OIDC, service principals, MFA
    tenancy/      org, workspace, membership, quotas, RLS context
    policy/       PDP interface; in-proc RBAC adapter now, OPA adapter later
    audit/        append-only, hash-chained, tenant + global streams
    tasks/        task aggregate, state machine, dependencies, idempotency
    registry/     agent + tool + capability registry, versions, autonomy level
    approvals/    approval requests, digest/action-bound grants
    events/       event catalogue, transactional outbox, relay, consumers
    artifacts/    content-addressed metadata, object-store port
    runtime/      agent execution contract, run lifecycle, budgets, kill switch
    workflow/     workflow port (in-proc state machine now, Temporal later)
    intelligence/ model gateway port (LiteLLM), prompts, evals, memory port
    trust/        verifier, evidence store, veto, provenance, trust roots
    centers/      one subpackage per center (se, mobile, complex, aidata, soc, noc, qa, evolution, command, product)
  shared/         ids, clock, errors, pagination, tracing (no domain logic)
```

Dependency rules (enforced by an import-linter contract, see 03 and 06):

- `api` -> modules (public `service`/`ports` only). Modules never import `api`.
- `centers/*` may depend on `runtime`, `tasks`, `registry`, `artifacts`, `policy`, `audit`, `events`; never on each other.
- `trust` depends only on `shared`, `audit`, `artifacts` (read), `events`. Nothing in `centers` or `runtime` can write to `trust` tables; they request verification through the `trust.ports.VerificationRequest` interface and receive a verdict they cannot override.
- Each module owns its tables (prefix or schema) and exposes no ORM models across the boundary.
- Cross-module reaction = events, not direct calls, except for synchronous policy checks.

## 4. Mapping existing code

| Existing | Becomes | Approach |
|---|---|---|
| `backend/app/api.py` (2510 lines) | `api/v1/*` routers + modules | Strangler: add new `/api/v1` routers beside legacy routes; move one resource at a time; keep legacy `/api/companies/...` until the frontend migrates |
| `backend/app/iam.py` | `modules/policy` RBAC adapter | Wire into `require_permission` dependency; legacy `require_company` becomes a shim over it |
| `backend/app/security.py`, `mfa.py`, session models | `modules/identity` | Keep behaviour; add JWKS/OIDC later |
| `backend/app/models.py` `Company` | `tenancy.Organization` (legacy name `company` kept as alias in DB) | Additive migration; do not rename tables in Phase 1 |
| `backend/app/distributed_runtime.py` | `modules/events` + `runtime` job queue | Generalize outbox to event envelopes; reuse tables 0020 |
| `aurora/aurora/contracts.py`, `agent.py`, `registry.py` | `modules/registry` + `runtime` contracts | Aurora package stays authoritative for contracts initially (Agent 3 extends it with an execution contract) |
| `aurora/aurora/verification.py`, `tvcp.py`, `execution.py`, `release.py` | `modules/trust` | Keep in `aurora/`; backend consumes via a thin adapter interface. Physical move deferred |
| `aurora/aurora/task_manager.py` (in-memory) | test double for `tasks` port | Real implementation is PostgreSQL in backend |
| `aurora/aurora/distributed.py` (`PostgresWorkQueue`) | Retire in favour of backend outbox/job tables | Decide in Phase 2; mark deprecated, no deletion now |
| `aurora/aurora/agents.py` analyzers | "deterministic agents" in `centers/software` | Register with versions and autonomy L0/L1 |
| `backend/app/software_*.py` | `centers/software` | Leave in place; add a module facade; move in Phase 3 |
| `frontend/` | `frontend/` unchanged | Add `/api/v1` client and tenant switcher |
| `observability/`, `ha/`, `scripts/dr` | `infra/` | Leave; reorganise only when Phase 7 touches deployment |

## 5. Physical restructuring recommendation

**Do not restructure physically now.** Reasons: (a) the backend test suite is not runnable in all environments and the key integration test is suspect, so a move has no safety net; (b) two agents are editing `backend/` and `aurora/` in parallel; (c) the Python import root `app` is referenced by Alembic, Dockerfiles, compose, CI and ~45 tests.

Recommended sequence:
1. Phase 0-1: create new code inside existing roots with the *target package structure* (`backend/app/modules/<name>/`, `backend/app/api/v1/`). Logical boundaries first, enforced by import-linter.
2. Phase 2: when two or more modules are stable and covered by tests, extract `aurora/` contracts into an installable package consumed by backend (`pip install -e ../aurora`), replacing nothing.
3. Phase 3+: only after a green CI with PostgreSQL service and import contracts in place, consider renaming `backend/app` -> `platform/` in one mechanical, reviewable commit.

## 6. Cross-cutting design

- **IDs**: new tables use UUIDv7 primary keys; legacy integer keys remain; public `/api/v1` exposes opaque string IDs with a prefix (`org_`, `tsk_`).
- **Tenant context**: middleware resolves tenant from the authenticated principal's membership (header `X-Aurora-Tenant` only as a selector validated against memberships) and issues `SET LOCAL app.tenant_id` per transaction; RLS policies key on it.
- **Errors**: RFC 9457 `application/problem+json` with `type` URIs under `https://errors.aurora.example/...` (placeholder), stable `code`, `trace_id`.
- **Events**: envelope `{id, type, version, tenant_id, occurred_at, trace_id, actor, data}`; names `aurora.<aggregate>.<event>.v<N>`; written to `event_outbox` in the same transaction; relay publishes to Redis Streams (Kafka only if volume demands, ADR-0004).
- **Audit**: every state change and every policy decision emits an audit record with actor type (human/agent/system), tenant, trace id; per-tenant hash chain with periodic anchor.
- **Trust roots**: policy bundles, verifier config, signing keys, approval rules are "protected paths"; neither runtime agents nor the evolution center can write them (enforced in `trust` and by CODEOWNERS/branch protection).

## 7. Technology adoption order (only when needed)

PostgreSQL+Redis (have) -> OpenTelemetry (Phase 1) -> OPA sidecar (Phase 1-2, behind policy port) -> LiteLLM + Temporal (Phase 2) -> MinIO (Phase 2) -> Qdrant (Phase 5) -> Cosign/Vault (Phase 7). Every adapter sits behind a port with an in-process fake so tests need no external service.
