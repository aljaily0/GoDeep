# 04 - Implementation Plan (Phases 0-8)

Conventions: each phase lists scope, dependencies, deliverables, test plan, security review, acceptance criteria. Acceptance criteria are binary and testable. "Done" requires evidence in CI, not a report. Phases 0-2 are concrete; 3-8 are outlines to be refined at phase entry.

---

## Phase 0 - Foundation (repo health, contracts, guardrails)

**Scope.** Make the existing code trustworthy to build on; decide the platform shape; add no features.

**Dependencies.** None.

**Deliverables.**
1. CI: `backend-tests.yml` gains a PostgreSQL 16 service container and sets `DATABASE_URL`/`TEST_DATABASE_URL`; migration-chain test and `test_health` run for real.
2. Repair or replace `backend/tests/test_authz_integration.py` engine construction (remove SQLite-era `check_same_thread`/StaticPool; use PostgreSQL test DB with per-test transaction rollback). Document in a test fixture module.
3. Characterization tests for the highest-risk legacy routes (tasks CRUD, members, approve/reject, audit) before any refactor.
4. Import-linter (or equivalent) contract file encoding the rules in 02 sec. 3 (initially only `aurora` <-> `backend` isolation and "no module imports `api`").
5. Enterprise ADRs 0001-0008 accepted (this folder).
6. Version policy: a single `VERSION` source; decide naming ("AURORA Platform" vs "AI Business OS legacy") and stop using "AURORA 1.x" for backend-only features.
7. OpenAPI snapshot test: export current schema, fail on unreviewed drift.
8. Remove nothing; mark `aurora/aurora/aurora/agent_factory.py` and `aurora/distributed.py` as deprecated-candidate in an ADR note (no code change in Phase 0).

**Test plan.** CI green on clean checkout; migration up/down on empty PostgreSQL; authz integration suite runs (not skipped) and asserts cross-company 404/403 for tasks, members, finance, software projects; aurora suite green.

**Security review.** Threat model (STRIDE) for the monolith + data flows; secrets inventory; confirm `validate_production_settings` is invoked at startup (verify in `main`/`api` startup path); dependency audit via `security-audit.yml`.

**Acceptance.** (a) CI shows zero skipped PostgreSQL tests; (b) cross-tenant integration tests pass on PostgreSQL; (c) import contracts enforced in CI; (d) ADRs merged; (e) OpenAPI snapshot committed.

---

## Phase 1 - Enterprise Core

**Scope.** Identity, tenancy (org -> workspace -> project), RBAC via policy port, audit, tasks, agent registry v1, approvals, API gateway conventions (`/api/v1`).

**Dependencies.** Phase 0.

**Deliverables (ordered).**
1. `shared` kit: RFC 9457 error model + exception handlers; cursor pagination (`limit`, opaque `cursor`, `next_cursor`); `Idempotency-Key` middleware backed by a table (key, tenant, request hash, response); trace-id propagation.
2. Tenancy: migrations adding `organizations`/`workspaces` (alias existing `companies`), UUID `public_id` on tenant-owned tables; tenant context dependency; `SET LOCAL app.tenant_id`; RLS policies (`USING tenant_id = current_setting('app.tenant_id')::...`, `FORCE ROW LEVEL SECURITY`) on tasks, agents, audit, projects first, then rest; separate DB role for app (non-owner, no BYPASSRLS) and for migrations.
3. Policy: `require_permission(perm, resource=None)` dependency calling `authorize()`; expand permission catalogue (`agents.run`, `approvals.decide`, `registry.manage`, `autonomy.set`, `audit.export`); every decision logged (allow and deny) to audit; migrate routes in batches with characterization tests; legacy `require_company` becomes shim.
4. Audit v2: `audit_events` table (actor_type, actor_id, tenant, action, resource, outcome, trace_id, prev_hash, hash); append-only enforced by revoke UPDATE/DELETE and trigger; verification job; export endpoint.
5. Tasks v1 (`/api/v1/tasks`): state machine (reuse aurora `_ALLOWED` semantics), dependencies, idempotency, assignee human or agent, SLA fields, events `aurora.task.created.v1`, `.updated.v1`, `.status_changed.v1`.
6. Events: `event_outbox` (generalize migration 0020 pattern), relay worker, schema registry (Pydantic models, JSON Schema export), consumer idempotency table.
7. Agent registry v1: `agents` v2 with `agent_key`, `version`, `capabilities`, `risk_class`, `autonomy_level` (default L1), `owner`, `lifecycle` (draft/certified/suspended/retired); seeded from `aurora/agent_catalog.json`.
8. Approvals v1: approval request/decision tables, digest+action bound (reuse `HumanApproval` shape), expiry, separation of duties (requester != approver).
9. Identity: OIDC relying-party (authorization code + PKCE) behind a feature flag, local login retained; JWT signing moves to asymmetric keys (RS256/EdDSA) with `kid` rotation; MFA enforceable by org policy; service principals for agents/workers.
10. Trust seed: `trust` module skeleton with `VerificationRequest`/`Verdict` ports and in-proc adapter to aurora `DeploymentGate`; evidence table; veto API (verdict `deny` is terminal for the subject digest).
11. OpenTelemetry tracing, correlation in JSON logs.

**Test plan.** Unit (policy matrix: every role x permission x scope); API contract tests vs OpenAPI 3.1 (schemathesis or equivalent); RLS tests running as the app role proving a query *without* filter returns zero foreign rows; tenant-fuzz test creating N tenants and asserting no read/write crossing for every `/api/v1` route; idempotency replay tests; outbox crash tests (kill between commit and relay, assert exactly-once-effect via consumer idempotency); audit chain tamper test; migration up/down on PostgreSQL; quantity-sensitive features (none in this phase; if any invoice/quota line items are added apply the global rule: quantity 1, 2, >2, mixed, totals).

**Security review.** RLS bypass review (superuser/owner role usage, `SECURITY DEFINER` functions, connection pooling with `SET LOCAL`); JWT algorithm confusion; OIDC state/nonce/PKCE; IDOR across all `/api/v1` paths; audit tamper-resistance; approval separation of duties; mass-assignment on registry fields (autonomy level changes require `autonomy.set` + approval).

**Acceptance.** All `/api/v1` routes return RFC 9457 errors and are cursor-paginated; RLS on all tenant tables verified by test as app role; zero tenant-leak in fuzz suite; policy decision logged for 100% of protected routes (asserted by test enumerating routes); audit chain verifies; `aurora.task.created.v1` observed by a test consumer exactly once-effect; legacy `/api/companies/...` still passes pre-existing tests.

---

## Phase 2 - Agent Platform

**Scope.** Agent execution contract, runtime, tool gateway, sandbox integration, model gateway, durable workflow, artifacts, verification gate in the run path.

**Dependencies.** Phase 1 (registry, policy, approvals, events, trust seed).

**Deliverables.**
1. Execution contract v1 (versioned, `extra="forbid"`): identity (tenant, project, task, run, agent key+version, autonomy level), declared tools/permissions, input/output schemas, budgets (tokens, cost, wall time, steps), data classification; backward compatibility rule (ADR-0005). Aurora `contracts.py` is the starting point.
2. Runtime: run lifecycle (queued -> running -> awaiting_approval -> verifying -> succeeded/failed/vetoed/cancelled), persisted; per-run budget enforcement; global and per-tenant kill switch checked before every step; concurrency limits.
3. Tool gateway: every tool call = policy check + audit + budget decrement + schema validation + timeout; tools registered with risk class; L0-L1 agents cannot call write-tools; L2 requires approval for side-effects; L3-L4 need explicit org policy (ADR-0007).
4. Sandbox: bind `DockerSandboxRunner` to tool executions needing code run; image digests allow-listed in the registry; network none by default; egress allow-list per tool.
5. Model gateway: LiteLLM behind `intelligence` port; central key custody; per-tenant budgets; prompt/version recorded in run record; replace direct OpenAI calls (`api.py`, `software_codegen.py`, `software_repair_provider.py`) behind the port (no behaviour change; fake model for tests).
6. Workflow: workflow port with Temporal adapter; first workflows: "task -> agent run -> verify -> human approval -> complete"; compensation on veto; durable timers for approvals.
7. Artifacts: MinIO/S3 port, content-addressed (`sha256:`) metadata with tenant scope; reuse `artifact_digest`; presigned URLs scoped and short-lived.
8. Verification in path: every run producing an artifact requests a verdict; runtime cannot mark `succeeded` for artifact-producing agents without `allow` verdict; veto -> terminal `vetoed`.
9. Agent evaluation: golden-task suites per agent version gating certification.
10. Migrate the 17 aurora agents into the registry as deterministic agents (L0/L1) with eval suites; label them honestly as analyzers.

**Test plan.** Contract tests with golden JSON for each contract version and a compat test ("v1 payload still validates on v1.x"); budget-exhaustion tests; kill-switch test (in-flight runs halt at next step); tool-gateway deny-path tests (unregistered tool, missing permission, over budget, bad schema, L1 write attempt); sandbox command-construction tests (existing) plus one opt-in real-container integration test in CI; workflow replay/determinism tests with Temporal test env; crash recovery (kill worker mid-run, run resumes or fails closed); verdict-veto tests; fake-LLM prompt-injection tests (tool output tries to escalate permission).

**Security review.** Prompt injection / confused-deputy review of tool gateway; sandbox escape review; SSRF via tools; secret exposure in prompts/logs; agent-to-agent trust (agents cannot approve own work or change registry/policy); cost-exhaustion DoS; artifact path traversal and cross-tenant object keys.

**Acceptance.** An agent run cannot execute a tool it was not granted (test); an artifact-producing run cannot complete without an `allow` verdict (test); kill switch halts runs within one step (test); budgets enforced (test); runs are replayable from audit + run records; no direct provider SDK call remains outside `intelligence` (lint check).

---

## Phase 3 - Software Engineering Center
**Scope.** Unify Software Factory with the runtime: repo connectors, branch/PR agents, build/test in sandbox, code-review agent via TVCP checks (static analysis, tests, dependency scan, security scan, architecture policy). **Deps:** P2. **Deliverables:** `centers/software` facade over `software_*.py`; PR-based flow (agents never push to protected branches); SBOM generation; architecture-policy checker run by import-linter. **Tests:** golden repo fixtures; repair-cycle regression (existing 20+ software tests kept); mutation of failing tests must block. **Security:** secret scanning in agent output; repo token custody. **Accept:** a task produces a PR whose merge requires verdict + human approval.

## Phase 4 - Mobile + Complex Systems
**Scope.** Mobile build/test farm adapters (device matrix, store packaging without auto-publish); Complex Systems: system/dependency modelling, impact analysis, simulation harness. **Deps:** P3. **Tests:** build reproducibility, model consistency checks. **Security:** signing keys never in agent scope; store credentials in Vault only. **Accept:** mobile artifact built and verified; impact report generated for a change.

## Phase 5 - AI & Data
**Scope.** Dataset/registry, pipelines, evals, Qdrant ingestion and RAG with tenant-scoped collections, model/prompt registry. **Deps:** P2. **Tests:** retrieval isolation across tenants; eval regression gates; PII redaction. **Security:** poisoning, tenant bleed in vector store, data residency. **Accept:** tenant A cannot retrieve tenant B vectors (test); eval gate blocks a regressed prompt.

## Phase 6 - Cyber Defense SOC + NOC
**Scope.** Authorized-asset registry (no action on unregistered assets; signed authorization with scope/time), detection/triage/response playbooks (defensive only), alerting, incident model, runbooks, SLOs. **Deps:** P1 (tenancy), P2 (tool gateway). **Tests:** out-of-scope asset action denied; alert-to-incident flow; chaos drills. **Security:** legal/ethical guardrails, no offensive tooling in registry (lint), human approval for containment actions at L2+. **Accept:** every SOC tool call carries an authorization reference verified by the gateway.

## Phase 7 - Trust & Deployment
**Scope.** Trust plane as separate deployable with its own DB role/identity; Cosign sign/verify, SLSA provenance, SBOM; Vault for secrets; OPA bundles signed; real deploy adapters (staging -> canary -> prod) using `ReleaseController` semantics; DR restore evidence. **Deps:** P1-P3. **Tests:** fail-closed under verifier outage; tampered artifact rejected; rollback drill; PITR restore drill with recorded evidence. **Security:** trust-root custody, key ceremony, separation of duties, break-glass audit. **Accept:** unsigned or unverified artifact cannot reach staging/prod in an automated test environment; verifier unavailable => deploy denied.

## Phase 8 - Controlled Evolution
**Scope.** Proposals for changes to agents/prompts/workflows only; shadow -> canary -> promote with rollback; protected-path guard (trust roots, approvals, security policy, verifier config) enforced at repo, DB and runtime. **Deps:** P7. **Tests:** attempted write to protected path is rejected at each layer; rollback restores previous agent version; evolution cannot raise autonomy level. **Security:** red-team of self-modification; objective-hacking review. **Accept:** evolution agent provably unable to modify trust roots (negative tests at three layers) and every promotion carries human approval + verdict.
