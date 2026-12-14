# 03 - Dependency Graph

## 1. Module dependency graph (target)

Arrows mean "depends on / may import the public port of". No cycles allowed; `trust` is a sink for requests and a source of verdicts only.

```mermaid
graph TD
  shared[shared: ids, errors, pagination, tracing]
  db[platform db + RLS context]
  identity --> shared
  identity --> db
  tenancy --> identity
  tenancy --> db
  audit --> tenancy
  events --> tenancy
  events --> db
  policy --> tenancy
  policy --> audit
  tasks --> policy
  tasks --> audit
  tasks --> events
  registry --> policy
  registry --> audit
  approvals --> policy
  approvals --> audit
  approvals --> events
  artifacts --> tenancy
  artifacts --> audit
  runtime --> tasks
  runtime --> registry
  runtime --> policy
  runtime --> approvals
  runtime --> artifacts
  runtime --> events
  workflow --> runtime
  workflow --> tasks
  intelligence --> policy
  intelligence --> audit
  runtime --> intelligence
  trust --> audit
  trust --> artifacts
  trust --> events
  runtime -. verification request .-> trust
  workflow -. verdict gate .-> trust
  deploy --> trust
  deploy --> artifacts
  deploy --> approvals
  centers --> runtime
  centers --> workflow
  centers --> tasks
  centers --> registry
  centers --> artifacts
  api --> centers
  api --> tasks
  api --> registry
  api --> approvals
  api --> identity
  evolution[centers.evolution] --> trust
  evolution -. "write forbidden (protected paths)" .-> trust
```

Forbidden edges (import-linter contracts): `trust -> runtime|centers|workflow|deploy`; `centers.X -> centers.Y`; any module -> `api`; any non-`trust` module writing `trust` tables; `centers.evolution` -> protected paths (trust roots, policy bundles, approval rules, security config).

## 2. Current repository graph (as-is)

```mermaid
graph LR
  frontend --> backend_api[backend/app/api.py]
  backend_api --> models
  backend_api --> iam
  backend_api --> security
  backend_api --> software_modules[software_*.py]
  backend_api --> OpenAI[(OpenAI API)]
  distributed_worker --> distributed_runtime
  distributed_runtime --> PG[(PostgreSQL)]
  distributed_runtime --> Redis[(Redis)]
  aurora_orch[aurora orchestrator] --> aurora_registry
  aurora_orch --> aurora_tasks[in-memory tasks]
  aurora_tvcp[aurora tvcp / gate / release] --> aurora_exec[docker sandbox]
  aurora_queue[aurora PostgresWorkQueue] --> PG
```
There is no edge between `backend/` and `aurora/`.

## 3. Phase dependencies

```mermaid
graph LR
  P0[Phase 0 Foundation] --> P1[Phase 1 Enterprise Core]
  P1 --> P2[Phase 2 Agent Platform]
  P2 --> P3[Phase 3 Software Eng]
  P2 --> P5[Phase 5 AI/Data]
  P3 --> P4[Phase 4 Mobile + Complex]
  P2 --> P6[Phase 6 SOC/NOC]
  P1 --> P7[Phase 7 Trust & Deployment]
  P2 --> P7
  P3 --> P7
  P7 --> P8[Phase 8 Evolution]
  P6 --> P8
  P5 --> P8
```

Notes:
- Phase 7's *trust core* (verdict persistence, veto API) is needed earlier. It is pulled forward into Phase 1 (evidence store + veto port) and Phase 2 (runtime gate). Phase 7 adds signing (Cosign), Vault, real deploy adapters.
- Phase 6 SOC needs the asset-authorization model from Phase 1 (tenancy) and the tool gateway from Phase 2.
- Phase 8 requires Phase 7 completely; evolution cannot start before protected-path enforcement and rollback exist.

## 4. Critical path

Phase 0 CI with PostgreSQL -> RLS + tenant context -> policy enforcement everywhere -> event catalogue/outbox -> agent registry v2 -> execution contract + tool gateway -> verification veto in runtime -> workflow engine -> centers.
