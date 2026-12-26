# AURORA Software Product Manufacturing Center — Increment A: Discovery & Architecture

- **Status:** Increment A complete. **PASS WITH DOCUMENTED ISSUES**. Discovery only: no source file modified, no test executed (read-only audit, policy rule 20).
- **Date:** 2026-12-25
- **Branch / HEAD:** `feature/aurora-enterprise` @ `f1cae8e` (UX transformation). Working tree: only Next-generated `frontend/tsconfig.json`, `frontend/next-env.d.ts`, `frontend/tsconfig.tsbuildinfo` (not task files).
- **Gate:** Increment B must not start until the owner reviews this report and answers the decisions in §13.

---

## 1. Verified current state

All facts below were checked in the repository (file:line cited). Earlier discovery notes were treated as hints only.

| Claim from earlier reports | Verified state |
|---|---|
| Next.js 15 + React 18 | `frontend/package.json` declares `next 15.5.29`. The installed `frontend/node_modules` is still 14.2.35, and the dev server on :3000 runs it. This is an environment issue, see §12. |
| Dark Sovereign design system | Present: tokens `frontend/app/_design-system/tokens/tokens.css` (navy canvas `#080F1C`, cyan `#00D5F2`, electric blue `#168BFF`), plus a light theme. **No violet and no named graphite token.** |
| 25 internal components | **28** components plus 5 logic modules (after the UX transformation). |
| IBM Plex Sans Arabic self-hosted | Yes: `styles/fonts.css`, `frontend/public/fonts/*.woff2` + OFL. |
| Server-driven navigation | **Not accurate.** Navigation is a static list `frontend/app/enterprise/_lib/nav.ts:26-64`, filtered by the server permission set. `backend/app/center_manifest.py` is static and is served by no API (used only by tests). |
| 16-stage engineering journey | Yes. The backend is the only stage authority: `backend/app/engineering_journey.py:26-28`. |
| Plan hashes + approval binding | Yes: `engineering_api.py:506-548` checks latest version, digest equality, validated status, tamper check, independent verification and no self-review. It creates an `enterprise_approvals` row with `artifact_digest` and a TTL. Execution re-checks the binding (`engineering_execution_service.py:259-271`). |
| Execution + verification | Yes, but **off by default**: `aurora_engineering_agent="0"`, `aurora_engineering_executor="0"` (`backend/app/config.py:56,60`). |
| `swe_*` secure execution library | Yes, real code: `aurora/aurora/swe_{contract,localize,patch,pipeline,scan,verifiers,workers}.py`. ADR-0009 governs it. |
| Migrations | **51** numbered migrations (0001–0051). The latest is `0051_notifications_rls.py`. |

### 1.1 Two parallel "factories" exist today

1. **Legacy Software Factory**: `/api/companies/{id}/software-projects…` (`backend/app/api.py:499-815`).
   - Tables `software_projects`, `software_tasks`, `software_task_runs`, `software_task_run_events`, `software_repair_*`.
   - It writes a scaffold or model-generated `src/test` pair, runs pytest in Docker and applies an evidence-based acceptance check.
   - Its `/plan` endpoint is a fixed 8-role template (`api.py:520-562`).
   - UI: `frontend/app/software-factory/page.tsx` (kanban, runs, approve dialog, test results).
2. **v1 Engineering center (governed)**: `/api/v1/organizations/{id}/engineering/…` (`engineering_api.py`, `engineering_execution_api.py`, mounted at `api.py:2887-2888`).
   - Flow: request → AI interpretation → plan (versioned, digest) → independent plan verification → human approval bound to the digest → isolated clone per execution → codegen through the AI Gateway → `swe_*` verifiers → Docker sandbox build+tests → independent re-run verifier → human acceptance bound to `diff_sha256`.
   - It **stops at a git tree id**: no commit, push, merge or deploy.

**Architectural conclusion:** the manufacturing center must be built **on the v1 governed path** (tasks, plans, approvals, executions, evidence). The legacy factory stays as a legacy path (no removal without authorization), and products can link to it.

---

## 2. Existing capabilities (reusable as-is)

| Capability | Where | Reuse in the factory |
|---|---|---|
| Durable task lifecycle, single transition table, `before_flush` guard | `backend/app/task_lifecycle.py:41-63`, `db.py:15` | Every manufacturing work package is a `tasks` row. No second task cycle. |
| Plans with `content_digest`, steps with `depends_on` | `task_plans`, `task_steps` (`models.py:630,653`, migration 0042) | Manufacturing-plan work packages and dependencies attach here. |
| Evidence: `execution_artifacts` (sha256, provenance, classification), `verification_records` (verdict, subject digest) | `models.py:676,703`, append-only triggers 0042:225-238 | All factory evidence (prototype digests, build artifacts, SBOM, scans, verification). |
| Digest-bound single-use approvals | `enterprise_approvals` (`models.py:443`), `consume_approval` (`enterprise_core.py:692`), requester ≠ decider (`enterprise_api.py:192-237`) | Prototype approval, plan approval, release approval, deployment-request approval. |
| Hash-chained HMAC audit + seal + anchor | `enterprise_audit_events`, `audit_seal.py`, `audit_anchor.py` | Every factory write and decision. |
| Transactional outbox / inbox / consumer cursors | `outbox_events`, `processed_events`, `event_consumer.py`, envelope `event_contracts.py:29` | Factory events (station transitions) feed the timeline and the control-room floor. |
| Tenant isolation: `resolve_tenant` + strict FORCE RLS + composite FK to `tasks(company_id,id)` | `enterprise_core.py:73-143`, migration 0041 | Every new factory table follows the 0042 pattern. |
| Kill switch (tenant + global) | `kill_switch_api.py`, `agent_kernel.py:377` | Checked by every factory worker step. |
| `swe_*` pipeline: zero-fuzz patch, symlink-safe snapshot, scope/diff budget/dependency/secret/SBOM-delta/baseline/ruff verifiers, signed `GateDecision`, `EvidenceBundle` | `aurora/aurora/swe_*.py` | Station 09 development and the PoC/development changes, through an adapter. |
| Docker sandbox: `--network=none`, read-only, cap-drop ALL, no-new-privileges, `--pull=never`, digest-pinned image, 1 CPU / 1 GiB / 128 pids / 300 s | `aurora/aurora/execution.py:210-278` | Station 11 builds and Station 12 tests, via new execution profiles. |
| Repository directory: operator-allowlisted roots `AURORA_REPO_ROOTS`, relative registration, no symlink/junction on any component, auth chain re-run per use, isolated `git clone --no-local` per execution, branch `aurora/task-t-exec-e` | `backend/app/engineering_repos.py:95-114`, `aurora/aurora/engineering/execution/workspace.py` | Repository management for manufactured products. Already meets §6.2 of the directive. |
| AI Gateway: tenant policy, budgets, PII/injection screening, kill switch, local-only purposes, egress off | `backend/app/ai_gateway_service.py`, `config.py:19,30` | Every AI role (analyst, architect, prototype engineer, developer). |
| Durable hash-chained workflow engine with `RetryPolicy`, leases | `aurora/aurora/workflow.py`, `engineering/execution/workflow.py` | Long-running station jobs (bounded retries, R3/R5 policies). |
| Design system (28 components), i18n AR/EN, RTL/LTR, reduced motion, polling hooks with backoff | `frontend/app/_design-system`, `enterprise/_lib/i18n.ts`, `engineering/_components/use-journey.ts:70-76` | The control room UI extends this. No parallel design system. |
| Journey components (`JourneySteps`, `JourneyTimeline`), `DiffViewer` | `frontend/app/enterprise/_journey/*`, `engineering/_components/DiffViewer.tsx` | Product journey and development workspace. |
| Supply-chain tooling as local pinned images | `ghcr.io/anchore/syft:v1.18.1`, `ghcr.io/aquasecurity/trivy:0.58.1`, `gcr.io/projectsigstore/cosign:v2.4.1` (present locally, used in Phase 7, `scripts/supply-chain/supply_chain_check.sh`) | Real SBOM, vulnerability scan and signing for manufactured artifacts. |

---

## 3. Missing capabilities

| Directive requirement | State |
|---|---|
| Software product registry + versions | **Missing.** `products` (`models.py:167`) is a commercial catalogue row (price, status). `software_projects` is legacy with a text `requirements_json`. |
| Requirements engineering (structured, versioned, traceable, certainty) | **Missing.** Only a text list and a deterministic `RequirementsAgent` (L0 analyzer). |
| Feasibility / estimation | **Missing.** |
| Architecture artifacts (C4, ADRs, contracts) | **Missing.** Only `ArchitectureAgent` cycle check; nothing is persisted. |
| UX/UI design artifacts | **Missing.** |
| Prototypes (wireframe / interactive / PoC) | **Missing entirely.** |
| Manufacturing plan, WBS, CPM, resource-constrained scheduling | **Missing.** There is no DAG/CPM/scheduler code anywhere (grep). |
| Build of arbitrary products | **Mostly missing.** One profile: `python-unittest` (`aurora/aurora/engineering/execution/profiles.py:34-44`). It runs compileall, has no network, does no dependency install and produces no packaged artifact. |
| CycloneDX/SPDX SBOM, signed provenance for manufactured artifacts | **Missing** in the factory path. `sbom_delta` is a dependency-delta parse only. The tooling exists as images. |
| Release records | **Missing.** `aurora/aurora/release.py` (canary/rollback contracts) is unwired. |
| Deployment records / authorization | **Missing.** `trust_deploy.py` has an in-memory `DeploymentPipeline` with HMAC test signing only. L3/L4 are not implemented anywhere. |
| Operations / maintenance of manufactured products | **Missing.** |
| Factory telemetry, bottlenecks, simulation | **Missing.** |
| Real-time push | **None.** No SSE or WebSocket. Everything polls, honestly labelled today. |
| Graph/diagram rendering in the UI | **None.** The only SVG is the icon set. No chart library. |

---

## 4. Architectural gaps

1. **Two factories, one truth needed.** The legacy factory and the v1 engineering center are separate. Decision: the factory uses v1 as its execution backbone, and the legacy path stays read-compatible (see §13 D5).
2. **Governance in `runner.build_center` is self-asserted.** `aurora/aurora/engineering/execution/runner.py:130-144` builds an in-memory `ManifestRegistry` approved by bootstrap principals on every run. The factory adapter must not widen this; the residual risk is documented (fixing it is a kernel change, out of scope unless approved).
3. **The event envelope has no `trace_id`** (`event_contracts.py:29`). Changing the envelope is a contract change. Factory events will carry `trace_id` in their payload under a versioned schema (`aurora.factory.*.v1`) instead.
4. **The center manifest is not served.** Navigation stays client-side and permission-filtered. The factory adds nav entries the same way, so the architecture is not changed.
5. **The AI pipeline is off by default and has zero providers by default** (`config.py:19,56,60`). Every purpose except `public_knowledge` is local-only, and **no local model is running on this host** (`127.0.0.1:11434` does not respond). See §12.
6. **`agent_catalog.json` agents are all L0 deterministic analyzers**, loaded only when `AURORA_AGENT_CATALOG` is set. The directive's "logical roles" map onto AI Gateway purposes plus these analyzers. No new agent framework.

---

## 5. Security risks (found during discovery)

| # | Risk | Severity | Proposed handling |
|---|---|---|---|
| S1 | Legacy `POST …/software-projects/{p}/runs/{r}/approve` (`api.py:815-829`) has **no requester ≠ approver check and no digest binding**. | High (approval bypass on the legacy path) | Fix first, in the backend (needs owner decision D4): reject self-approval and bind to the run's request digest. Add tests. |
| S2 | Legacy `software_test_runner.py:14` uses the **unpinned tag** `python:3.12-slim`. | Medium (supply chain) | Pin by digest when the factory build profiles are added (Increment F). |
| S3 | The `/software-factory` route gate is `projects.read` (`nav.ts:37`, `page.tsx:306`), while the backend requires `software.read`/`software.write` (`api.py:340-341`). | Low (the UI shows a page the API then refuses; no data leak) | Frontend fix (aligns the gate with the backend). |
| S4 | `agents`, `departments`, `knowledge_documents`, `automation_rules` tables have no RLS (application filters only). | Medium (pre-existing) | Out of factory scope. Documented for a later hardening task. |
| S5 | `distributed_jobs` / `distributed_outbox` have no tenant column. | Low (platform tables) | Factory jobs must **not** use them. They use tenant-scoped tables only. |
| S6 | `software_repair_budget.py` is in-memory only. | Low | Factory budgets use durable `ai_budget_counters` and the new per-job attempt counters. |
| S7 | 30 empty `sed*` directories left by `sed -i` across the tree (untracked, harmless). | Hygiene | Remove only with owner approval. |

Controls the factory must keep (non-negotiable):
- producer ≠ verifier ≠ approver;
- digest-bound single-use approvals;
- fail-closed sandbox;
- no egress;
- no deployment execution;
- bounded retries;
- kill switch on every step;
- no secrets to any model;
- no external providers.

---

## 6. Data model gaps and proposed model

Pattern for every new table (copying 0042):
- `organization_id` integer NOT NULL;
- strict FORCE RLS policy;
- composite FKs that include the tenant column;
- append-only triggers for evidence/history tables;
- `created_by` and timestamps;
- additive migrations only (0052+);
- no change to existing tables beyond nullable link columns.

| Table (new) | Purpose | Key columns / reuse |
|---|---|---|
| `factory_products` | Software product registry | `key`, `name`, `family` (capability registry id), `lifecycle_stage`, `status`, nullable `business_product_id` → `products` (link, not duplicate), nullable `legacy_software_project_id` → `software_projects`, nullable `repository_id` → `engineering_repositories` |
| `factory_product_versions` | Product versions | `version` (semver where it fits), `status`, `content_digest` |
| `factory_requirements` | Versioned requirements (append-only revisions) | `req_key` (REQ-001), `kind` (functional/non-functional/security/accessibility/regulatory/performance/business-rule), `statement`, `certainty` (confirmed/assumed/open), `priority`, `acceptance_criteria` JSON, `revision`, `supersedes_id`, `content_digest` |
| `factory_artifacts` | Architecture, design and feasibility documents (typed) | `kind` (c4_context/container/component, adr, api_contract, event_contract, db_design, journey, screen_spec, feasibility, …), `version`, `schema_version`, `body` JSON, `content_digest`, `status` |
| `factory_prototypes` | Wireframe / interactive / PoC with versions | `kind`, `version`, `spec` JSON (screens, flows, states), `content_digest`, `approval_id` → `enterprise_approvals`, `poc_task_id` → `tasks` for a technical PoC |
| `factory_prototype_reviews` | Review feedback per prototype version (append-only) | `verdict`, `findings` JSON, `reviewer` |
| `factory_trace_links` | Traceability graph | `(from_type, from_id) → (to_type, to_id)`, `relation` (satisfies/derives/implements/verifies/…). Nodes include existing `tasks`, `execution_artifacts`, `verification_records`. Orphan check enforced by the API. |
| `factory_jobs` | One station run for a product version | `station_id`, `task_id` → `tasks` (composite FK), `status` (IDLE…MAINTENANCE semantics per station), `attempt`, `max_attempts`, `queued_at`/`started_at`/`ended_at`, `resource_demand` JSON, `blocked_reason` |
| `factory_builds` | Build records | `build_id`, `product_version_id`, `source_revision`, `source_tree_hash`, `profile_id`, `image_digest`, `toolchain` JSON, `config_digest`, start/end, `result`, `artifact_digests` JSON, `sbom_artifact_id`, `provenance_artifact_id` |
| `factory_releases` | Release candidates and releases | `version`, `artifact_manifest_digest`, `gate_results` JSON (hard gates), `approval_id`, `rollback_of` |
| `factory_deployment_requests` | Deployment **requests only** | `target_key`, `release_id`, `eligibility` JSON, `approval_id`, `status` (requested/eligible/denied/approved-not-executed) |
| `factory_maintenance_items` | Bugs, patches, dependency updates, technical debt | linked to product version and evidence |
| `factory_simulations` | Simulation scenarios and results | `is_simulation=true` CHECK, input snapshot digest. **Never joined into production metrics.** |

Reused, not duplicated: `tasks`/`task_plans`/`task_steps` (work packages), `execution_artifacts`/`verification_records` (all evidence), `enterprise_approvals`, `enterprise_audit_events`, `outbox_events`, `kernel_agent_executions`, `ai_usage_records`, `engineering_repositories`.

**End-to-end trace chain:** Requirement → (`satisfies`) design artifact / prototype → (`implements`) task → execution (diff sha256) → build (artifact digests) → test/scan evidence → verification record → release → deployment request. Every "why" question in §7.1 of the directive becomes a graph query over `factory_trace_links` plus the existing foreign keys.

---

## 7. Integration gaps

- **AI roles:** no local model, so AI-drafted requirements, architecture, prototype specs and code are **BLOCKED** until a local model is configured (owner decision D1). Every station must still work with human-authored input. AI is an assistant, never a prerequisite.
- **Build toolchains:** only `python-unittest`. Proposed new digest-pinned, offline profiles:
  - `python-pytest-build` (packaged wheel/sdist);
  - `node-build` (from the local `node:20-alpine` image, pinned by digest; offline install from a vendored lockfile cache only, no network);
  - `static-web` (HTML/CSS/JS bundle).
- **Unsupported toolchains:** no Java/Go/Rust/.NET SDK images, mobile SDKs, desktop packagers or GPU. Those product families are registered as **design-and-prototype only** in the capability registry (honest limitation).
- **Signing:** cosign is available. A factory **test signing key** (not a trust root, never production) is needed for provenance on this host (owner decision D6).
- **Deployment targets:** none authorized, so Station 16 = eligibility + approval request only.
- **Real-time:** no push channel. The control room uses controlled polling with backoff, a visible "last updated" time and a "polling" label. An SSE channel is a later, optional addition.

---

## 8. Frontend gaps

- No factory control room, product workspace, prototype viewer, planner (Gantt/critical path), dependency graph or simulation lab.
- No graph rendering. It will be built as **in-house SVG React components** (no new dependency), consistent with the design system.
- Tokens lack **violet** and **graphite**. They will be added to the **existing** token files with a contrast test (extension, not a parallel system).
- The `/software-factory` route gate mismatch (S3).
- Interactive prototypes need a **safe prototype player**: data-driven (screens, components from the design system, transitions, states) and rendered from the stored spec. **No arbitrary code execution, no `dangerouslySetInnerHTML`, no iframe of generated code.**

---

## 9. Testing gaps

- No DOM/component test framework in the frontend (logic-only vitest). UI evidence comes from real browser screenshots (CDP script, as in the UX task).
- PostgreSQL RLS tests require the `aurora-test-pg` runner (55432). Every new table gets a strict-RLS cross-tenant test (Scenario N).
- There is no test of the legacy approval self-approval gap (S1).
- Math modules (CPM, scheduling, bottlenecks, simulation) are new pure code. They get exhaustive deterministic unit tests (known small graphs, multi-branch, zero-duration, cycles rejected, resource conflicts).
- Builds and scans need Docker. On this host Docker is available, so those tests run for real (otherwise BLOCKED, never PASS).

---

## 10. Target architecture

**Modular monolith, respecting ADR-0008.**

```
aurora/aurora/factory/            (pure kernel logic, no backend import, no DB)
  stations.py        station registry (18 stations: id, inputs, outputs, gate rules, capabilities)
  families.py        product capability registry (platforms, languages, build/test tools, packaging,
                     scanners, deployment targets, known limitations, supported=True/False per stage)
  workflow.py        workflow templates per family/risk -> DAG; validation (acyclic, reachable, gates);
                     rework = new workflow revision with bounded rework count
  lifecycle.py       product lifecycle state machine (single transition table, like task_lifecycle)
  schedule.py        CPM (ES/EF/LS/LF/slack/critical path) + resource-constrained serial
                     schedule-generation scheme (deterministic priority rules)
  estimate.py        historical / three-point estimates with explicit confidence and source
  bottleneck.py      per-station λ, μ, W, L, utilization over one consistent window
  readiness.py       hard gates (not averages): requirements coverage, tests ran and passed,
                     critical vulns = 0, independent verification pass, provenance verified,
                     license policy, approvals bound to digests
  simulate.py        discrete-event simulation over a snapshot; output tagged SIMULATED
  trace.py           traceability graph checks (orphans, coverage, impact)

backend/app/
  factory_models.py / migrations 0052+   tables in section 6 (RLS, append-only evidence)
  factory_service.py                     lifecycle, jobs, events (outbox), approvals, trace links
  factory_api.py                         /api/v1/organizations/{org}/factory/... (tenant deps, permissions)
  factory_execution_adapter.py           maps work packages -> existing engineering tasks/executions (swe_*)
  factory_build_service.py               build/test/SBOM/scan/sign over the Docker sandbox profiles
  factory_worker.py                      advances station jobs (kill switch, leases, bounded retries)

frontend/app/software-factory/          (existing route, rebuilt into the control room)
  page.tsx            Factory Control Room (floor + overview + timeline + bottlenecks)
  products/[id]/      Product manufacturing workspace (tabs per station group)
  _factory/           floor SVG, station panel, product token, planner (Gantt/CPM), trace graph,
                      prototype player, simulation lab (clearly marked SIMULATED)
```

### 10.1 Stations and the product lifecycle

- **Stations are code, not data.** Stations 01–18 are fixed definitions in `aurora/factory/stations.py`. Each defines:
  - input artifacts;
  - output artifacts;
  - entry gate (what must exist and be approved);
  - exit gate (evidence required);
  - the AI purpose it may use;
  - whether a human decision is required.
- **Workflow templates** per family and risk select and order stations. Examples:
  - a static web prototype skips Stations 16–17;
  - a regulated enterprise system requires every gate.
- **The workflow is validated as a DAG.** Rework creates a **new workflow revision** (counter, max N), so the graph stays acyclic and the history stays append-only.
- **Each station run is a `factory_jobs` row** bound to a `tasks` row (existing lifecycle). Transitions emit outbox events `aurora.factory.job.{queued,started,waiting,blocked,completed,failed}.v1` and `aurora.factory.product.stage_changed.v1`. The event payload includes `trace_id`, `product_id`, `version` and `evidence_ref`.

### 10.2 How a real prototype is produced

| Type | What it is | How it is produced | What it is NOT |
|---|---|---|---|
| Wireframe | Screen layout, page structure, navigation map | Structured `spec` (screens → regions → design-system component placeholders, nav edges) rendered as SVG by the UI. Authored in a form, or drafted by the local model when available. | Not a working app. Labelled **VISUAL PROTOTYPE**. |
| Interactive | Clickable screens, transitions, states, forms with validation rules | The same spec plus `transitions`, `states` and `form rules`, played by the **safe prototype player** using real design-system components. Requirement links per screen/interaction. | Not backend-connected. Labelled **INTERACTIVE PROTOTYPE – SIMULATED DATA**. |
| Technical PoC | Proof that a technique, integration or risk works | An **engineering task** on a registered repository through the existing v1 journey: plan → digest → approval → `swe_*` sandbox execution → tests → independent verification. | Not a product. Labelled **TECHNICAL PROOF OF CONCEPT** with its evidence. |

- **Approval (Station 07).** Approval is an `enterprise_approvals` row with `artifact_digest = prototype.content_digest`, operation `factory.prototype.approve`, requester ≠ decider and a TTL. Any change creates a new version and digest, so the old approval does not apply to it.
- **Validation.** Requirement coverage (every in-scope requirement linked to ≥1 screen/flow) and acceptance criteria are checked deterministically and stored as `verification_records`.

### 10.3 From approved prototype to full manufacturing

1. Station 07 approval (digest-bound) is the entry gate of Station 08.
2. Station 08 builds the WBS:
   - work packages become `task_plans`/`task_steps` and engineering `tasks`, with dependencies;
   - CPM plus resource-constrained scheduling;
   - plan approval is bound to the plan digest (the existing mechanism).
3. Station 09 runs each package through the **existing engineering execution path**, via the adapter (`swe_*`, sandbox, verifiers). There is no second engine.
   - **Human-assisted development** is supported without a model by a human-supplied patch entering the same verifiers. This is a new `HumanPatchWorker`: the producer is the human, and the verifier is still independent.
4. Stations 11–14:
   - build in digest-pinned offline profiles;
   - SBOM (syft) and vulnerability scan (trivy) of the produced artifact;
   - secret scan (`swe_scan`);
   - license policy from the SBOM;
   - provenance statement signed with the factory test key;
   - independent verification by the existing `result_verifier` (separate container re-run) plus `readiness.py` hard gates.
5. Station 15 creates a release candidate bundling the artifact digests, SBOM, scans, verification and approvals.
6. Station 16 records a **deployment request** with eligibility results and an approval request. **No deployment is executed** (no authorized target, L4 not implemented).

### 10.4 Scheduling and optimization (math)

- **Graph.** G = (V, E). V = work packages/stations, E = finish-to-start dependencies. Validated acyclic (Kahn's algorithm); a cycle is rejected with its member list.
- **CPM.** Forward pass `ES(i) = max(EF(p))` over predecessors, `ES = 0` for sources, `EF = ES + d`. Backward pass `LF(i) = min(LS(s))` over successors, `LF = project EF` for sinks, `LS = LF − d`. Slack = `LS − ES`. Critical path = slack 0 (with a tolerance for float durations). Tests:
  - known textbook networks;
  - multi-branch;
  - parallel critical paths;
  - zero-duration milestones;
  - a single node.
- **Resource-constrained scheduling.** Serial schedule-generation scheme. Each resource has a capacity per time unit (CPU, memory, worker concurrency, sandbox slots, build slots, tenant quota).
  - Priority rules: min LFT, then min slack, then priority, then id (deterministic).
  - Infeasibility (a demand above capacity) is reported, never silently clipped.
  - A CP-SAT/MILP solver is **not added** (no new dependency). The benchmark harness is in place, and a solver is proposed only if the heuristic gap is shown.
- **Multi-objective.** Objectives are reported separately: makespan, resource-hours, cost, risk-weighted failure probability, queue wait, requirement coverage.
  - The UI compares candidate schedules on a **Pareto set** (non-dominated filter).
  - If a weighted sum is ever used, its weights, input snapshot digest, algorithm and feasibility status are stored with the result.
- **Estimation.**
  - With n ≥ 5 historical samples of the same station/profile: median and P10–P90 from history.
  - Otherwise: a three-point (PERT) estimate from the declared complexity, labelled **low confidence**, with the source shown.
  - Never displayed as a measurement.
- **Bottlenecks.** Per station over one window T:
  - arrival rate λ = arrivals/T;
  - throughput = completions/T;
  - mean sojourn W from job timestamps;
  - L = time-average jobs in system;
  - utilization ρ = busy time / (T × servers).
  - Little's law L = λW is shown only when the window is in steady state (|arrivals − completions| small relative to the total). Otherwise it is marked "not applicable".
  - Units are stated (jobs, jobs/hour, hours).
- **Simulation.**
  - Discrete-event simulation from a snapshot of the real configuration with user-changed parameters (workers, capacities, durations, failure rates).
  - Deterministic seeded randomness.
  - Results live in `factory_simulations` only, render in a separate "SIMULATED SCENARIO" area with a distinct visual treatment, and never feed production KPIs.

### 10.5 How factory motion appears in the UI

- **Floor.** An SVG floor of station nodes (grouped in the 6 phases: Discover → Design → Prototype → Build → Assure → Deliver/Operate), with conveyor paths between them.
- **Product tokens** sit at the station given by their **real** current job. When a polled job/event shows a transition, the token animates along the path (CSS transform; disabled under `prefers-reduced-motion`, which shows a position change instead).
- **No event is generated client-side.**
- **Station status.** IDLE / READY / RUNNING / WAITING / BLOCKED / DEGRADED / FAILED / MAINTENANCE, plus a separate **NO DATA** state (never shown as IDLE).
- **Station detail.** Click a station: active jobs, queue depth, average duration, failure rate, resource use, assigned workers/agents, recent events, bottleneck flag.
- **Product journey.** Click a product token: its journey (existing `JourneySteps`/`JourneyTimeline`) and trace graph.
- **Header.** "Polling every N s · last updated hh:mm:ss". There is no "real-time" claim.
- **Overview figures** come from API aggregates. A figure without a source shows "unavailable", never 0.
- **Accessibility.** Keyboard: stations and tokens are focusable buttons with labels. There is a list/table alternative view of the floor for screen readers.
- **RTL.** The flow direction mirrors under RTL.

### 10.6 Product capability registry (initial, honest)

| Family | Design / prototype | Build here | Test here | SBOM/scan/sign | Deploy |
|---|---|---|---|---|---|
| Web application (static / Node) | Yes | Yes (after the `node-build` / `static-web` profiles) | Yes (unit tests in sandbox). Browser E2E: **gap** | Yes | Request only |
| Backend / API (Python) | Yes | Yes (`python-*` profiles) | Yes | Yes | Request only |
| Enterprise SaaS (Python + Node) | Yes | Partial (per component) | Partial | Yes | Request only |
| AI / ML applications | Yes | Python only, CPU only, no GPU | Partial | Yes | Request only |
| Mobile, Desktop, Embedded/Edge | Yes | **No toolchain**: not supported | No | No | No |
| Java / Go / Rust / .NET products | Yes | **No pinned images**: not supported | No | No | No |
| Microservices / distributed | Yes (architecture) | Per service, if Python/Node | Partial | Yes | Request only |

---

## 11. Implementation sequence (with justified reordering)

| Order | Increment | Content | Why this order |
|---|---|---|---|
| 0 | **Fix-first** (small) | S1 legacy approval check; S3 route gate. Both with tests. | Approval bypass must not carry into the new center. |
| 1 | **B: Domain foundation** | `aurora/factory/{stations,families,workflow,lifecycle,trace}` + migrations (products, versions, trace links, jobs) + service/API + outbox events + RLS tests | Everything depends on it |
| 2 | **E-core: Planner math** (pure) | `schedule.py`, `estimate.py`, `bottleneck.py`, `readiness.py` with exhaustive unit tests | Pure, independent and low risk. Needed by C/D/I. Moved earlier. |
| 3 | **C: Requirements & Architecture** | Requirements (versioned, certainty, duplicates/conflicts heuristics, coverage), artifacts (C4/ADR/contracts as typed JSON) | |
| 4 | **D: Prototype Studio** | Specs, versions, safe player, reviews, digest-bound approval | |
| 5 | **I: Control room (first cut)** | Floor + overview + timeline over real jobs/events | Gives the visible center early on real data. Extended after F–H. |
| 6 | **E-plan: Manufacturing planner** | WBS → tasks/steps, plan approval, Gantt/CPM UI | |
| 7 | **F: Engineering & build** | Adapter to the v1 execution path, `HumanPatchWorker`, new pinned offline profiles, build records | |
| 8 | **G: QA, security, verification** | Test records, syft SBOM, trivy scan, license policy, cosign provenance (test key), independent verification, hard gates | |
| 9 | **H: Release & deployment request & maintenance** | Release candidates, deployment requests (no execution), maintenance items | |
| 10 | **J: Optimization & simulation** | Pareto comparison, simulation lab (separate store) | |

### 11.1 Verification per increment

Incremental test policy (CLAUDE.md):
- new tests per increment;
- changed-component tests;
- integration tests for the touched API boundaries;
- PostgreSQL strict-RLS cross-tenant tests for every new table (sequential, `aurora-test-pg`);
- authz/approval tests whenever approvals are touched;
- frontend: logic vitest + `tsc` + real-browser screenshots (AR/EN, RTL/LTR, desktop/mobile, dark/light).

No full regression is run unless a shared interface or security boundary changes (stated per increment).

### 11.2 Expected acceptance-scenario feasibility on this host

| Scenario | Feasible here? |
|---|---|
| A Idea → requirements | Yes, human-authored. AI drafting BLOCKED until a local model exists. |
| B Requirements → architecture | Yes (human-authored typed artifacts + trace links). AI drafting BLOCKED likewise. |
| C Prototype manufacturing | Yes (wireframe + interactive via spec/player). PoC needs the engineering executor flag. |
| D Prototype approval (digest) | Yes |
| E Manufacturing plan | Yes |
| F Secure development | Yes via `HumanPatchWorker` + existing verifiers/sandbox. AI-generated code BLOCKED without a model. |
| G Build & testing | Yes for Python/Node after the profiles (Docker present) |
| H Security & verification | Yes (syft/trivy/cosign images present, independent re-run verifier) |
| I Release candidate | Yes |
| J Controlled delivery | Request + eligibility + approval only (by design) |
| K Visualization | Yes (polling, labelled) |
| L Failure recovery | Yes (controlled failing build/test in sandbox, bounded retries) |
| M Simulation separation | Yes |
| N Tenant isolation | Yes (PostgreSQL RLS tests) |

---

## 12. Dependencies that block full execution

1. **No local model** (Ollama on 127.0.0.1:11434 is not responding).
   - **Blocked:** AI analyst, architect, prototype drafting and code generation.
   - **Not blocked:** all human-authored and deterministic paths.
2. **The engineering pipeline is off by default** (`AURORA_ENGINEERING_AGENT/EXECUTOR=0`). PoC/development execution needs these on in the dev environment, plus `AURORA_REPO_ROOTS` with an allowlisted root.
3. **Toolchains:** host has Docker 29.5, Node 24, Python 3.11 and .NET 10 SDK (host only, no sandbox image). There are no Java/Go/Rust/mobile toolchains. Local images: `python:3.11-slim`, `python:3.12-slim-bookworm`, `node:20-alpine`, syft, trivy, cosign.
4. **No authorized deployment target.** Station 16 is request-only.
5. **No production signing key / trust root.** Only a factory test key is possible (decision D6).
6. **`frontend/node_modules` is Next 14** while `package.json` says Next 15. The owner's dev server must not get `npm install`. UI verification continues on the running server, as in the UX task.
7. **PostgreSQL RLS tests** need the `aurora-test-pg` container (available from earlier phases).

---

## 13. Decisions required before Increment B

| # | Decision | Recommendation |
|---|---|---|
| D1 | Local AI model for factory AI roles | Proceed **without** AI first (every station works human-authored + deterministic); mark AI roles BLOCKED. Set up a local model later as a separate approved step. |
| D2 | Permissions | **Reuse existing** permissions to avoid an authorization-policy change: `software.read` (view), `software.write` (author/run), `tasks.approve` (approvals). New `factory.*` permissions only if the owner wants finer control. |
| D3 | Routes | Rebuild the existing `/software-factory` route into the control room and **add** sub-routes `/software-factory/products/[id]/…`. No existing route is removed. The legacy kanban stays reachable as a "Legacy runs" tab. |
| D4 | Fix-first backend security fix S1 (legacy approval self-approval) | Approve the fix (small backend change + tests). |
| D5 | Legacy factory | Keep it as legacy (read/write unchanged). Factory products may link to a legacy software project. No removal. |
| D6 | Signing | Generate a **factory test key** (local, labelled non-production) for provenance signing in this environment. No trust-root change. |
| D7 | New database tables (migrations 0052+) | Approve the additive tables in §6 (RLS, no change to existing tables except nullable link columns). |
| D8 | Empty `sed*` directories (30) | Remove them (untracked, harmless hygiene). |

### 13.1 Owner answers (2026-12-25)

| # | Answer |
|---|---|
| D1 | Without AI first. AI roles are shown as BLOCKED until a provider is authorized. **Amended the same day:** the owner requires Claude Code as an optional, governed provider behind a provider-independent interface. See `CLAUDE_CODE_INTEGRATION_ASSESSMENT.md`. |
| D2 | Reuse the existing permissions (`software.read`, `software.write`, `tasks.approve`). No authorization-policy change. |
| D3 | Rebuild `/software-factory` into the control room and add sub-routes under it. The legacy board stays reachable. |
| D4 | Approved: fix the legacy approval self-approval gap (S1) with tests. |
| D5 | Not asked separately. The plan keeps the legacy factory unchanged (follows from D3). |
| D6 | Approved: a local, non-production factory test signing key. |
| D7 | Approved: additive migrations 0052+ for the tables in §6. |
| D8 | **Not approved.** The empty `sed*` directories stay. |
