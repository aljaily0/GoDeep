# ADR-0005: Agent execution contract and its versioning

- Status: Proposed
- Date: 2026-12-13
- Related: `aurora/aurora/contracts.py` (`TaskSpec`, `AgentResult`, `extra="forbid"`), `aurora/aurora/agent.py` (`AgentContext`)

## Context
Current contract: `TaskSpec` + `AgentContext(correlation_id, permitted_actions)` -> `AgentResult`. No tenant, run id, autonomy level, budget, tool declaration, or schema version.

## Decision
- The contract is a set of Pydantic models with explicit `contract_version` (semver `MAJOR.MINOR`) in every request/response and persisted run record.
- Models use `extra="forbid"`; MINOR = additive optional fields only; MAJOR = anything else. A registry entry declares the contract MAJOR it supports; the runtime refuses mismatches (fail closed).
- Agent versions are immutable once certified; behavior change = new agent version.
- Context carries: tenant, project, task, run, agent key+version, autonomy level, budgets, permitted tools, trace id.
- Golden-file tests per released contract version; a compatibility test replays old payloads against the current parser.
- Deprecation window: one MAJOR overlap, announced via registry metadata.

## Consequences
+ Agents can evolve and be rolled back independently.
- Registry and runtime must both understand versions (Phase 1 registry v2, Phase 2 runtime).
