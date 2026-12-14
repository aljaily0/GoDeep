# Agent Platform - Increment 1 (Phase 2 foundations)

Contract version: `aurora.agent-contract/v1`. No LLM calls, no network, no new dependencies
(Pydantic already a dependency).

## What existed (unchanged)
- `aurora/contracts.py`: `TaskSpec`, `TaskRecord`, legacy `AgentResult` (output_refs/summary/metadata),
  `VerificationEvidence`, `PromotionDecision`.
- `aurora/agent.py`: `Agent` ABC, legacy `AgentContext` (correlation_id, permitted_actions).
- `aurora/registry.py`: `AgentRegistry` (runtime Agent objects; register/get/list, no lifecycle).
- `aurora/agents.py`, `agent_factory.py`: 17 analysis agents + default registry.
- `aurora/orchestrator.py`, `task_manager.py`: task DAG execution; no budgets/tools/lifecycle checks.
- `aurora/execution.py` (Docker sandbox, approval), `verification.py`, `tvcp.py`, `release.py`, `distributed.py`, `api.py`.
- `agent_catalog.json`: only `{id, version}` per agent; **not read by any code** before this increment.

## What was added
| File | Content |
|---|---|
| `aurora/agent_contract.py` | Versioned Pydantic contract: AgentRequest, AgentExecutionContext, AgentManifest, AgentCapability, AgentResult, AgentExecutionEvent, AgentError, ProposedAction, EvidenceReference, ExecutionLimits, SecurityPolicy etc.; `AutonomyLevel` L0-L4 (manifest default cap L2); `AgentState` lifecycle + `LEGAL_TRANSITIONS`, `IllegalTransitionError`. All models `extra=forbid`, carry `schema_version`. |
| `aurora/platform_registry.py` | `ManifestRegistry`: validates manifests, enforces lifecycle (REGISTERED, VALIDATED, APPROVED, ACTIVE, SUSPENDED, DEPRECATED), only ACTIVE is executable (`get_executable`), autonomy > L2 needs an `AutonomyGrant` from a principal that is neither the agent nor the registrant, approver != registrant, `agent:`-principals can never register/transition/grant. `load_catalog_manifests()` for the catalog. |
| `aurora/execution_guard.py` | `ExecutionGuard`/`GuardSession`: lifecycle check, allowed_tools (context tools must be a subset of manifest tools), limits must be within manifest resource_limits, step/cost/timeout budgets, bounded recursion via `spawn_child` (child inherits, never widens, tools and remaining budget), emits `AgentExecutionEvent`s to an `EventSink`; `approve_result()` refuses agent self-approval. Protocols: `EventSink`, `AgentRuntime`, `WorkflowEngine`. |
| `scripts/export_json_schemas.py` | Generates `contracts/json-schemas/*.schema.json` (9 files). |
| `contracts/json-schemas/` | Generated schemas. |
| `tests/test_agent_platform.py` | 28 targeted tests. |
| `agent_catalog.json` | Migrated: each entry keeps `id`+`version` and adds name, description, domain, capabilities, tool_permissions, autonomy_level (L0). Top-level `catalog_version` kept; `manifest_schema` added. Original backed up outside the repo. |

## Design notes
- Legacy `contracts.AgentResult` and new `agent_contract.AgentResult` coexist; import the new one from `aurora.agent_contract`. Not merged, to avoid breaking `StructuredAgent`/tests.
- Legacy `AgentRegistry`/`Orchestrator` are **not yet wired** to `ManifestRegistry`/`ExecutionGuard`; wiring is the next increment.
- Plug points (not implemented): `WorkflowEngine` (future Temporal/LangGraph), `AgentRuntime` (future LangGraph node), `EventSink` (future audit store from Agent 2's audit service).
- The nested `aurora/aurora/aurora/agent_factory.py` is a byte-identical stray duplicate of `aurora/aurora/agent_factory.py`; left in place.

## Known limitations
- Registry is in-memory; principals are plain strings (identity/authn comes from the backend tenancy work).
- Timeout is checked at step boundaries, not pre-emptive.
- Catalog tool_permissions are empty (L0 analysis agents); real permissions are a policy decision.
