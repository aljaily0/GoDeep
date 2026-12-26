# 05 - Readiness Matrix

## الملخص التنفيذي (Arabic)

تصنيف الجاهزية أدناه صارم: لا نضع "منفّذ ومُتحقَّق" إلا إذا وُجد اختبار يغطي القدرة. في بيئة هذا التقييم لم يمكن تشغيل اختبارات الـbackend التي تستورد `app.api` (غياب `psycopg` ولم يُسمح بالتثبيت)، ولم يُسمح بتشغيل اختبارات `aurora/`. الاختبارات التي شُغلت فعليًا: `test_iam_policy.py` و`test_distributed_runtime.py` (قاطع الدائرة) نجحت (7 نجاحات مع ملف الترحيل المتعثر بسبب `psycopg`). لذلك معظم القدرات مصنفة "منفذة وغير مكتملة التحقق" مع الإشارة إلى الاختبار الموجود. لا توجد أي قدرة على مستوى المراكز العشرة أو Temporal/LangGraph/LiteLLM/Qdrant/MinIO/OPA/Vault/Cosign/OIDC (غير منفذة). عزل tenant مطبق في طبقة التطبيق فقط ولا يوجد RLS.

## Legend

- **V** = Implemented & verified: code exists AND a named test covers it AND it was either re-run by this assessment or runs in the project's own CI without external services. In this assessment only items marked "re-run" qualify as V; items with a test that I could not run are **I** with the test cited.
- **I** = Implemented, not fully verified (code present; test exists but not re-run here, or test needs PostgreSQL/Docker, or coverage is partial).
- **P** = Partial.
- **N** = Not implemented.
- **B** = Blocked by external dependency (cannot be completed without infra/decision outside the code).

Test re-run evidence (full commands in 00 sec. 5): `tests/test_iam_policy.py` and `tests/test_distributed_runtime.py` passed (7 passed total in the 3-file run). `tests/test_migration_chain.py` failed to run (`psycopg` missing). Aurora tests not run.

## 1. Foundations

| Capability | Status | Evidence / test | Notes |
|---|---|---|---|
| Password hashing (Argon2) | I | `backend/app/security.py`; used by `test_authz_integration.py` fixtures | |
| JWT sessions w/ revocation (jti/sid/tv) | I | `test_token_jti.py`, `test_authz_integration.py::test_logout_revokes_presented_access_token`, `::test_disabling_member_invalidates_existing_access_token` | Not re-run |
| TOTP MFA | I | `test_mfa_service.py` (4 tests) | Not re-run; login-path MFA enforcement not covered by a seen test |
| Login rate limiting | I | `test_auth_rate_limit.py` | in-process only |
| OIDC / SSO | N | - | |
| Service principals / agent identity | N | - | |
| Tenant isolation, application layer | I | `test_authz_integration.py` cross-tenant tests (e.g. `test_user_cannot_access_another_company`, `test_company_scoped_records_cannot_be_modified_through_another_tenant`) | Fixture engine suspect (SQLite-era args on psycopg URL); not re-run; cannot be claimed V |
| Tenant isolation, PostgreSQL RLS | N | - | |
| Org/workspace hierarchy | N | `companies` only | |
| RBAC role matrix (library) | V | `test_iam_policy.py` (re-run, pass) | Covers `authorize()` only |
| RBAC enforcement on routes | P | `require_company` role tuples on ~91 routes; `authorize()` on 1 route | Different mechanism than the tested engine |
| Policy-as-code (OPA) | N | - | |
| Backend audit trail (rows) | I | `audit()` helper; asserted indirectly in integration tests | mutable, unchained |
| Tamper-evident audit (hash chain) | I | `aurora/tests/test_tvcp.py` | file-based, aurora only; not re-run |
| Tasks CRUD + status, backend | I | `test_authz_integration.py` (approve/edit/search), `test_task_action_directive_separation.py` | |
| Task state machine, aurora | I | `aurora/tests/test_foundation.py::test_task_idempotency_and_transition_rules` | in-memory only; not re-run |
| Task idempotency (API) | P | aurora only | backend API has none |
| Agent registry (DB, basic) | P | `agents` table, `/agents` routes | no versions/levels |
| Agent registry (in-memory, versioned catalog) | I | `aurora/tests/test_phase2_agents.py` | not re-run |
| Agent runtime/execution contract | N | - | `Orchestrator.execute` is a minimal loop |
| Workflow engine (Temporal/LangGraph) | N | - | |
| Run lifecycle state machine (software) | I | `test_software_run_lifecycle.py` | pure logic, would pass without DB but not re-run |
| Postgres job queue + outbox | I | `aurora/tests/test_distributed.py` (skipped without `TEST_DATABASE_URL`); backend `distributed_runtime.py` has no test of outbox publish found | unverified; two implementations |
| Redis Streams event transport | I | `distributed_runtime.py`; `test_redis_sentinel_config.py` (config only) | publish/consume not tested |
| Versioned event catalogue | N | - | |
| Circuit breaker | V | `test_distributed_runtime.py` (re-run, pass) | |
| Artifacts: digest function | I | `aurora/tests/test_tvcp.py` | not re-run |
| Artifact store (MinIO/S3) | N | - | |
| Independent verification (TVCP) | I | `aurora/tests/test_tvcp.py` | library; not integrated; not re-run |
| Fail-closed deployment gate | I | `aurora/tests/test_foundation.py` (3 gate tests) | not re-run |
| Veto in real flows | N | - | |
| Docker sandbox adapter | I | `aurora/tests/test_execution.py` | command build with injected runner; no live container test |
| Digest/action-bound human approval | I | `aurora/tests/test_execution.py` | external signature verifier injected |
| Release controller / canary | I | `aurora/tests/test_release.py` | injected adapters; no real deploy |
| Signing (Cosign), SBOM, provenance | N | - | |
| Secrets management (Vault) | N | - | |
| Prod config fail-closed | I | `test_config_security.py` | |
| Security headers | I | `test_security_headers.py` | |

## 2. Cross-cutting

| Capability | Status | Evidence |
|---|---|---|
| `/api/v1` namespace | N | routes are `/api/...` |
| RFC 9457 errors | N | `HTTPException` with Arabic text |
| OpenAPI 3.1 contract/snapshot tests | N | FastAPI auto OpenAPI exists (version not asserted) |
| Cursor pagination | N | offset/limit style pagination on projects/products/tasks (`test_projects_are_paginated_and_company_scoped`) |
| Prometheus metrics + JSON logs | I | `test_observability.py` |
| OpenTelemetry tracing | N | |
| Alert rules / SLOs | N | |
| DB migrations (Alembic, 21 revs) | I | `test_migration_chain.py` (static; failed to run here for `psycopg`; PG-backed part skipped w/o `TEST_DATABASE_URL`) |
| Scheduled backup | I | `test_scheduled_backup.py`; `scripts/dr/*` unexecuted |
| PostgreSQL HA (Patroni) | P | `ha/patroni`, compose; report states no live failover test |
| Redis Sentinel | P | config + `test_redis_sentinel_config.py`; no live failover test |
| CI with PostgreSQL service | N | `backend-tests.yml` has no service container |
| Frontend (Next.js/React/TS) | I | CI runs `tsc` and build; no UI tests |
| LiteLLM / model gateway | N | direct OpenAI SDK calls |
| Qdrant / RAG | N | |
| LangGraph | N | |
| Kubernetes/Helm | N | |

## 3. Autonomy and governance

| Capability | Status | Notes |
|---|---|---|
| Autonomy levels L0-L4 model | N | no field/enforcement; agents have `allowed_tools_json` only |
| Human approval before AI-generated output is accepted | I | backend: task output returns `review_required` (`api.py` ~L2027), `complete-after-review` route; covered indirectly in `test_authz_integration.py::test_editing_approved_task_returns_it_to_review` |
| Kill switch | N | |
| Protected-path / evolution guard | N | |
| Software repair cycle with budget/policy | I | `test_software_repair_budget.py`, `_policy.py`, `_cycle.py` etc. (not re-run) |

## 4. Centers

| Center | Status | Evidence |
|---|---|---|
| Software Engineering | P | `backend/app/software_*.py` + ~20 `test_software_*.py`; aurora analyzers |
| Mobile | N | |
| Complex Systems | N | |
| AI & Data | N | |
| Cyber Defense SOC | N | |
| NOC & Observability | P | Prometheus/Grafana/Loki configs only |
| Quality & Independent Verification | P | TVCP library |
| Controlled Evolution | N | |
| Enterprise Command Center | P | dashboard + AI-CEO briefing endpoints |
| Product Lifecycle | P | CRM/projects/products CRUD |

## 5. Blocked items (external dependency)

| Item | Blocker |
|---|---|
| Running backend suite locally | `psycopg` not installed in assessment environment; PostgreSQL needed |
| Live HA failover/PITR proof | needs multi-host infra |
| Cosign/Vault/OIDC IdP | needs external services/decisions (IdP choice, KMS) |
| Temporal / Qdrant / MinIO integration tests | need service containers in CI |
| Production deploy adapters | need target environment and credentials (out of scope for agents by policy) |
