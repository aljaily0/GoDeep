# 01 - Gap Analysis

Severity: **C** critical (blocks enterprise multi-tenant claim or safety), **H** high, **M** medium, **L** low. Phase = roadmap phase (see 04) that should close it.

## 1. Foundations (spec priority order)

| # | Foundation | Gap | Sev | Phase |
|---|---|---|---|---|
| F1 | Identity | No OIDC/SSO; HS256 shared secret (no key rotation, no JWKS); no refresh tokens; no service/agent identities; MFA not enforceable by policy; no SCIM; no break-glass flow | H | 1 |
| F2 | Multi-tenancy | No PostgreSQL RLS; tenant filter hand-written per query (a single missed filter leaks data); no tenant-context session variable; no org -> workspace -> project hierarchy; integer PKs (enumerable); cross-tenant tests only at API level, and the main integration suite is suspect (00 sec. 4.3) | C | 1 |
| F3 | Policy | Authorization engine (`iam.py`) unused by ~all routes; no OPA / policy-as-code; no resource-level ABAC, no per-action decisions logged; permission catalogue lacks agent/autonomy/approval permissions | C | 1 |
| F4 | Audit | Backend audit rows mutable, not hash-chained, no export/retention, no actor type (human/agent/system), no correlation/trace id; aurora chain is a local file | H | 1 |
| F5 | Tasks | No idempotency keys in backend API; no dependency model for general tasks; no versioned task contract; two task models | H | 1 |
| F6 | Agent Registry | No versioning, capabilities, autonomy level, owner, lifecycle state, risk class; `allowed_tools_json` is free-form text | H | 1-2 |
| F7 | Agent Runtime | No execution contract (input/output schema, budget, tools, level); no tool gateway; no kill switch; no per-run limits; OpenAI called directly from route handlers | C | 2 |
| F8 | Workflow | No durable workflow engine (Temporal) or graph runtime (LangGraph); no human-in-the-loop step; no retries/sagas/compensation at business level | H | 2 |
| F9 | Independent Verification | TVCP exists but is not invoked by backend; no verdict persistence; no veto API; verifier shares repo/process trust with builder; signature verifier is "an external command" nobody provisions | C | 1-7 |
| F10 | Artifacts | No object store, no content-addressed registry, no provenance (SLSA), no SBOM attach, no Cosign signing/verification | H | 2/7 |

## 2. Cross-cutting

| Gap | Sev | Phase |
|---|---|---|
| API: no `/api/v1`, no OpenAPI 3.1 contract tests, no RFC 9457 errors (errors are Arabic free text), no cursor pagination, no idempotency header, no rate limits beyond login | H | 0-1 |
| Events: no versioned event catalogue (`aurora.task.created.v1`), outbox exists but only for `ops.noop` jobs and without event schema/consumer registry | H | 1 |
| Structure: `api.py` is a 2510-line single module; 91 call sites of auth dependency; refactor risk is high without characterization tests | H | 0-1 |
| Secrets: no Vault/KMS; secrets in env; `mfa_encryption_key` single Fernet key, no rotation | H | 7 |
| Observability: Prometheus HTTP metrics and JSON logs exist; no OpenTelemetry traces, no trace-id propagation, no alert rules, no SLOs | M | 1/6 |
| Supply chain: no SBOM, no Cosign, no pinned base image digests in Dockerfiles (not verified for every image) | H | 7 |
| Data: Alembic is Postgres-only but tests that need Postgres are skipped without `TEST_DATABASE_URL`; no CI service container proven for it (`backend-tests.yml` sets no Postgres service) | H | 0 |
| i18n/localization: Arabic-only error strings in the API | M | 1 |
| Frontend: Next.js (acceptable as React+TS) but no tenant switcher, no admin/IAM UI, no autonomy/approval UI | M | 1-2 |
| Rate limiting / abuse: only login limiter, in-process (not shared across replicas) | M | 1 |
| Disaster recovery: scripts exist, no executed restore evidence | M | 7 |

## 3. Planes

| Plane | Missing |
|---|---|
| Enterprise Command | Portfolio/objective model, autonomy dashboard, approval inbox, global kill switch, cost/budget views |
| Control | API gateway/edge (authn, rate limit, schema validation), policy decision point, approval service, tenant/quota service |
| Intelligence | LiteLLM gateway, model/prompt registry, eval harness, guardrails/PII handling, Qdrant + ingestion, memory scopes |
| Execution | Tool gateway, sandbox integration into runtime, ephemeral workspaces, egress control, resource quotas; gVisor/Kata (aurora roadmap lists as remaining) |
| Data | RLS, object storage (MinIO/S3), vector store, retention/legal hold, data classification |
| Trust & Verification | Verifier service with its own identity/DB, veto API wired into promotion paths, evidence store, trust-root registry, signing (Cosign), policy bundle signing, protected-paths guard for evolution |
| Deployment/Runtime | K8s/Helm or equivalent, environment promotion, GitOps, canary integration with real adapters (aurora `ReleaseController` uses injected stubs) |

## 4. Centers

| Center | Gap (everything unless noted) |
|---|---|
| Software Eng | Unify Software Factory (backend) with aurora agents; real code/PR agents; repo integration; review gate through TVCP |
| Mobile | Entire center (build farm, device matrix, store release) |
| Complex Systems | Entire center (system models, simulation, dependency/risk analysis) |
| AI & Data | Entire center |
| Cyber SOC | Entire center; must be restricted to authorized-asset registry, defensive only; needs asset-authorization model first |
| NOC & Observability | Alerting, incident model, runbooks, SLO engine, topology |
| Quality & Verification | Test-orchestration service, flaky-test mgmt, independent re-verification, evidence UI |
| Controlled Evolution | Change proposals, protected-path enforcement, shadow/canary for agents, rollback, approval chain |
| Enterprise Command Center | See plane |
| Product Lifecycle | Roadmap/release/feedback loop objects |

## 5. The 10 most important gaps (ranked)

1. No database-enforced tenant isolation (RLS) and hand-written tenant filters (F2).
2. Authorization engine not applied; no policy-as-code (F3).
3. Trust & Verification plane is an unconnected library; no veto in real flows (F9).
4. Two disconnected platforms (`backend/` and `aurora/`) with duplicated queues/tasks/agents and no decided relationship (ADR-0008).
5. No agent execution contract / tool gateway / kill switch (F7).
6. No durable workflow engine; aurora task store is in-memory (F8).
7. API contract: no `/api/v1`, RFC 9457, pagination, idempotency, OpenAPI contract tests.
8. No versioned event catalogue; outbox carries only `ops.noop`.
9. Identity: HS256 shared secret, no OIDC, no service identities.
10. Test confidence: backend suite not runnable here, key integration test suspect, no PostgreSQL service in CI -> "verified" claims are weak (see 05, 06).
