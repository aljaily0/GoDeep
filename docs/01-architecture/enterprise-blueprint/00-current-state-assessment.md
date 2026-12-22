# 00 - Current State Assessment

Snapshot date: 2026-12-13. Method: direct code inspection of `backend/`, `aurora/`, `frontend/`, `observability/`, `ha/`, `docker-compose*.yml`, `.github/workflows`, compared against the Arabic reports at the repo root. Reports were treated as claims, not evidence.

> Note: Agents 2 and 3 were editing `backend/` and `aurora/` in parallel while this was written. New files seen mid-run (e.g. `aurora/aurora/agent_contract.py`, `aurora/aurora/execution_guard.py`) are NOT assessed here. This document describes the pre-programme baseline.

## الملخص التنفيذي (Arabic executive summary)

المستودع يحتوي على نظامين منفصلين تمامًا لا يستوردان بعضهما: (1) `backend/` وهو تطبيق FastAPI ناضج نسبيًا لإدارة الأعمال (AI Business OS) مع هوية وجلسات وMFA وRBAC على مستوى الشركة (tenant) وPostgreSQL وRedis Streams ومراقبة وHA تجريبي، و(2) `aurora/` وهي حزمة Python صغيرة (~1000 سطر) تحتوي عقودًا مكتوبة وسجل وكلاء ومنسقًا في الذاكرة وبوابة تحقق تفشل مغلقة (fail-closed) وسجل تدقيق متسلسل بالتجزئة. معظم الوكلاء الـ17 هم محللون حتميون (deterministic) وليسوا وكلاء ذكاء اصطناعي. لا توجد: عزل tenant على مستوى قاعدة البيانات (RLS)، أخطاء RFC 9457، مسارات `/api/v1`، OIDC، OPA، Vault، Temporal، LangGraph، LiteLLM، Qdrant، MinIO، Cosign، أو أي من المراكز العشرة. التقارير العربية تبالغ في عدة نقاط (انظر قسم التناقضات). لا يمكن تشغيل اختبارات الـbackend في هذه البيئة بسبب غياب `psycopg`. الخلاصة: الأساس جيد كنقطة انطلاق لطبقات الهوية والتحقق، لكن النظام بعيد عن مواصفات AURORA Enterprise.

## 1. Inventory

| Area | What exists (code-verified) | Size / evidence |
|---|---|---|
| `backend/app/api.py` | Single monolithic FastAPI module: ~99 routes under `/api/companies/{company_id}/...`, auth, tasks, CRM/finance/products/knowledge, AI-CEO planning, agent execution, software factory | 2510 lines, one file |
| `backend/app/models.py` | 21 SQLAlchemy tables, integer PKs, `company_id` FK as tenant key | 349 lines |
| `backend/alembic/versions` | 21 migrations 0001-0021 | `backend/alembic/versions/` |
| `backend/app/iam.py` | Static role->permission map (owner/admin/manager/operator/viewer), `authorize()` with tenant-scope checks, deny-by-default | 63 lines |
| `backend/app/security.py`, `mfa.py` | Argon2 hashing (pwdlib), HS256 JWT with `jti`/`sid`/`tv` claims, Fernet-encrypted TOTP | small |
| `backend/app/auth_rate_limit.py`, `security_headers.py`, `resilience.py`, `observability.py` | login rate limiter, security headers middleware, circuit breaker, JSON logs + Prometheus middleware | small |
| `backend/app/distributed_runtime.py` | PostgreSQL `distributed_jobs` + `distributed_outbox`, Redis Streams publisher, advisory-lock leader election, Sentinel support | 256 lines |
| `backend/app/software_*.py` (~20 modules) | "Software Factory": project/task/run lifecycle, codegen via OpenAI, repair cycle, test runner, acceptance, quality metrics | ~1500 lines |
| `frontend/` | Next.js 14.2.30 / React 18 / TS 5.5 app router, ~12 pages | `frontend/app/` |
| `aurora/aurora/` | contracts (Pydantic), `Agent` ABC, `AgentRegistry`, `InMemoryTaskManager`, `Orchestrator`, `DeploymentGate`, TVCP verifier + hash-chained `AuditLog`, `DockerSandboxRunner`, `HumanApprovalGate`, `ReleaseController` (canary), `PostgresWorkQueue` | ~1000 lines |
| `aurora/aurora/agents.py` | 17 "agents" (requirements, architecture, database, testing, security, code_review, devops, backend, frontend, api_engineering, infrastructure, integration, refactoring, reliability, performance, knowledge, meta_agent) | Deterministic payload analyzers; no LLM calls |
| `aurora/policies/deployment-gate.json` | Policy JSON (default deny, required checks, human-approval list) | Read by TVCP only for shape checks, not an OPA policy |
| `observability/`, `ha/patroni`, `scripts/dr` | Prometheus, Grafana provisioning, Loki/Alloy, Patroni/etcd/HAProxy lab, DR shell scripts | configs only |
| `.github/workflows` | backend-tests, aurora-control-plane, security-audit | CI definitions |
| Tests | backend: 148 `def test_` across 43 files; aurora: 34 across 6 files | see 05 |

## 2. Mapping to the specification

### 2.1 Planes

| Plane | Existing | Assessment |
|---|---|---|
| Enterprise Command | Next.js dashboard, AI-CEO briefing/plan endpoints (`api.py` ~L1000-1110) | Business dashboards only. No portfolio/OKR/autonomy console. AI-CEO "plans" are OpenAI JSON or a local fallback (`make_plan`, `api.py` ~L300) |
| Control | `backend/app/api.py` auth/tasks/members; `aurora/orchestrator.py` | Backend has persistent tasks; aurora has in-memory only. No API gateway, no policy engine, no approvals framework beyond per-feature endpoints |
| Intelligence | OpenAI direct calls in `api.py`, `software_codegen.py`, `software_repair_provider.py` | No LiteLLM, no model routing, no prompt/version registry, no Qdrant/RAG, no eval harness |
| Execution | `aurora/execution.py` DockerSandboxRunner; backend `software_worker.py`, `worker.py`, `distributed_worker.py` | Sandbox is unit-tested with an injected runner only; not wired to any agent. Distributed worker allowlist is `ops.noop` only (per Phase 10 report; consistent with `distributed_worker.py`) |
| Data | PostgreSQL + Alembic; Redis; no object store; no vector DB | Single shared schema, no RLS, integer IDs |
| Trust & Verification | `aurora/verification.py`, `tvcp.py`, `execution.py` (approval gate), `release.py` | Real, fail-closed logic with tests, but a library: nothing in `backend/` calls it; signature verification is an injected external command; no persistent evidence store |
| Deployment/Runtime | Dockerfiles, compose (base, ha, app-ha), Patroni lab, DR scripts | Lab-grade. No Kubernetes/Helm/Terraform, no Cosign, no SBOM pipeline beyond `security-audit.yml` |

### 2.2 Ten centers

| Center | Status |
|---|---|
| Software Engineering | Partial. Backend "Software Factory" (plan -> task -> run -> approve -> test -> repair) plus aurora's analyzer agents. Disjoint implementations. |
| Mobile | None |
| Complex Systems | None |
| AI & Data | None (only OpenAI calls). No pipelines, datasets, evals, model registry |
| Cyber Defense SOC | None. (`aurora` SecurityAgent is an attestation checklist; its own output says "not a vulnerability scan") |
| NOC & Observability | Partial infra only: Prometheus/Grafana/Loki configs, `/metrics`, worker heartbeat exporter. No alerting rules, no incident model |
| Quality & Independent Verification | Partial: TVCP (aurora) is the seed. Not integrated |
| Controlled Evolution | None. `meta_agent` only flags agent metric anomalies |
| Enterprise Command Center | Minimal (dashboard) |
| Product Lifecycle | Minimal (CRM/projects/products CRUD) |

### 2.3 Foundation services (spec priority order)

| Foundation | Where | Verdict |
|---|---|---|
| Identity | `backend/app/security.py`, `mfa.py`, `api.py` auth block | Local password + JWT HS256 + TOTP + revocable sessions. No OIDC/SSO, no refresh tokens, no service identities, no key rotation (symmetric secret). Default dev secrets guarded by `validate_production_settings` |
| Multi-tenancy | `company_id` columns; `require_company()` per route | Application-layer only; 30 explicit `company_id ==` filters in api.py, enforced by hand per query. No RLS, no tenant-context middleware, no org hierarchy (org -> workspace -> project) |
| Policy | `backend/app/iam.py`; `aurora/policies/deployment-gate.json` | Static role map. Only ONE route (`/iam/permissions`, `api.py` L896) calls `authorize()`; ~91 `current_user` dependencies and routes use legacy `require_company(roles=...)` (Phase 13 report admits this). No OPA |
| Audit | `AuditLog` table + `audit()` helper (backend); hash-chained JSONL `AuditLog` (aurora) | Backend audit is plain mutable rows (no chain, no immutability, written in same txn as action - good). Aurora chain is a local file, not shared |
| Tasks | backend `tasks` table with status/priority/assignee; aurora `TaskSpec` | Two models. Backend has no idempotency-key on tasks API (aurora's `TaskSpec` does); no dependency graph in the main `tasks` table (software tasks have `dependencies_json`) |
| Agent Registry | backend `agents` table (name, purpose, `allowed_tools_json`); aurora in-memory `AgentRegistry` | No versions, capabilities, autonomy level, owner, lifecycle, certification |
| Agent Runtime | backend `/agents/{id}/run`, execute-assigned-tasks; aurora `Orchestrator.execute` | No execution contract, no tool-gateway, no budget/limits, no sandbox binding |
| Workflow | Status transitions in `software_run_lifecycle.py`, aurora `_ALLOWED` map; Postgres queue + Redis streams | No Temporal/LangGraph, no durable multi-step workflows, no human-task steps |
| Independent Verification | aurora TVCP | See above; library only |
| Artifacts | `software_worker_artifacts` table (migration 0016), `artifact_digest()` in aurora | No object store, no content-addressed registry, no SBOM/provenance |

## 3. Verified strengths

- Fail-closed `DeploymentGate` (`aurora/aurora/verification.py`) covering missing/failed/mismatched/unsigned evidence; tests in `aurora/tests/test_foundation.py`.
- Hash-chained audit log with tamper detection (`aurora/aurora/tvcp.py`), tests in `test_tvcp.py`.
- Digest-pinned, network-none, cap-drop Docker command builder (`execution.py`), tests in `test_execution.py` (command construction, not a live container).
- Token revocation model (jti, sid, `token_version`) in `current_user` (`api.py` ~L249).
- `validate_production_settings` fails closed on weak secrets/CORS/hosts (`config.py`).
- Transactional outbox pattern implemented in SQL (`distributed_runtime.py`).
- Careful, honest "limitations" sections in aurora docs (`aurora/docs/ARCHITECTURE.md`).

## 4. Contradictions: reports vs code

1. **Version chaos.** `README_VERSION_2.46.0_AR.md` is a cumulative changelog whose top section is older than `RELEASE_NOTES_2.53.0_AR.md`. FastAPI app is `2.53.0` (`api.py` L34). `aurora/pyproject.toml` is `0.7.0`, aurora docs stop at Phase 7, while root reports claim AURORA 1.0.0 (Phase 10), 1.1.0 (11), 1.2 (12), 1.3.0 (13). "AURORA 1.x" in those reports describes `backend/` features, not the `aurora/` package. Two version lines are conflated.
2. **"AURORA" names two different things.** Root phase 8-13 reports describe the backend platform; `aurora/` phases 1-7 describe the control-plane library. Phase numbering collides with the spec roadmap (Phase 7 in aurora = Governed Release; spec Phase 7 = Trust & Deployment).
3. **SQLite remnants.** The 2.46 changelog (~L1462) says migrations were validated on a fresh SQLite database; `config.py` and `database_url.py` now reject non-PostgreSQL. `backend/tests/test_authz_integration.py` builds `create_engine("postgresql+psycopg://", connect_args={"check_same_thread": False}, poolclass=StaticPool)` - a SQLite-era pattern; `check_same_thread` is not a psycopg argument. This suite most likely cannot run as written against PostgreSQL; treat its "integration coverage" claim as unverified.
4. **Phase 13 RBAC/ABAC.** Report says RBAC/ABAC is a central engine. Code: the engine exists but is consumed by a single read endpoint; enforcement everywhere else is the legacy role tuple. The report discloses this partially; it should not be read as "authorization migrated".
5. **MFA/sessions.** Report text and code agree (`/mfa/*`, `GET`/`DELETE /auth/sessions`). Login MFA check not independently traced; MFA is optional per account, not enforceable per role.
6. **Aurora "17 agents".** README/catalog present 17 specialized agents; `agents.py` shows they are payload analyzers (list/dict checks). No model, no tools. `SecurityAgent` self-documents "Attestation check only".
7. **Distributed runtime (Phase 10).** Claims Transactional Outbox + Redis Streams: code matches. But the only registered job type is `ops.noop`, so no business workload uses it. `aurora/distributed.py` (`PostgresWorkQueue`) is a second, independent queue implementation duplicating this concern.
8. **HA (Phase 11).** Report explicitly says no live failover/PITR test was executed; no test in repo covers this (only `test_redis_sentinel_config.py` for config parsing). Treat HA as "configured, unproven".
9. **Duplicate file.** `aurora/aurora/aurora/agent_factory.py` is a byte-identical stray copy of `aurora/aurora/agent_factory.py`.
10. **Language.** API error strings are Arabic literals inside handlers; spec requires RFC 9457 problem details with stable machine codes.
11. **Test claims.** Validation reports cite passing counts; in this environment `psycopg` is not installed so the backend API tests cannot import `app.api` (`ModuleNotFoundError: psycopg`). Pass counts could not be reproduced here (see 05).

## 5. Read-only test runs performed

| Command (cwd) | Result |
|---|---|
| `python -m pytest -q -p no:cacheprovider tests/test_iam_policy.py tests/test_authz_integration.py tests/test_health.py tests/test_distributed_runtime.py tests/test_migration_chain.py` (backend/) | Collection errors for `test_authz_integration.py` and `test_health.py`: `ModuleNotFoundError: No module named 'psycopg'` (env limitation, nothing installed per rules). |
| `python -m pytest -q -p no:cacheprovider tests/test_iam_policy.py tests/test_migration_chain.py tests/test_distributed_runtime.py` (backend/) | `3 failed, 7 passed, 1 skipped`. The 3 failures are in `test_migration_chain.py` (same missing `psycopg` import via Alembic env); the skip is "requires disposable PostgreSQL TEST_DATABASE_URL". `test_iam_policy.py` and `test_distributed_runtime.py` (circuit breaker) pass. |
| `aurora/` pytest | Attempt was blocked by the tool permission layer; NOT run. Aurora tests are therefore classed "tests exist, not re-run by this agent". |
