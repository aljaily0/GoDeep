# ADR-0008: One platform or two? (`aurora/` vs `backend/`)

- Status: Accepted (owner decision, 2026-12-13: one platform — `aurora/` is the agent-and-trust kernel, `backend/` is the enterprise services platform)
- Date: 2026-12-13

## Context (code-verified)
`backend/` (AI Business OS: iam, tenancy by `company_id`, Postgres, Redis outbox, software factory) and `aurora/` (contracts, registry, in-memory tasks, orchestrator, TVCP, release, sandbox, own Postgres queue) share no imports. Both implement tasks, agents, queues, audit. Reports use "AURORA" for both. Versions differ (`backend` app 2.53.0; `aurora` package 0.7.0).

## Options
A. Two products, loosely coupled (HTTP between them). Rejected: duplicates identity/tenancy/audit and splits trust.
B. One platform; `backend/` is the platform shell (identity, tenancy, tasks, API), `aurora/` becomes the agent-and-trust kernel consumed as a library (contracts, registry port, orchestrator semantics, TVCP, sandbox, release). **Chosen.**
C. Merge folders now. Rejected: no test safety net, parallel edits, high risk (02 sec. 5).

## Decision
Adopt B, incrementally:
1. `aurora` is the source of truth for agent/trust contracts; `backend` consumes via adapters implementing ports (tasks, registry, audit, approvals).
2. Backend DB is the only system of record; `aurora.task_manager.InMemoryTaskManager` stays as a test double; `aurora.distributed.PostgresWorkQueue` is deprecated in favour of the backend outbox/job tables once Phase 2 lands (not deleted before).
3. One version line: the platform version is authoritative; `aurora` package keeps its own semver as a library.
4. Naming: "AURORA Platform" = both; legacy "AI Business OS" modules remain under that name until migrated.
5. Physical restructure deferred (see 02 sec. 5).

## Consequences
Single trust, tenancy and audit story. Requires a dependency direction rule: `aurora` must not import `backend`; `backend` imports `aurora` only through its public package API.
