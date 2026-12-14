# Agent Platform - Increment 2 (wiring, trust ports, tool gateway, injection defence)

Builds on `AGENT_PLATFORM_INCREMENT_1.md`. No LLM calls, no network, no new dependencies, no
LangGraph/Temporal (Protocols only). `aurora` imports nothing from `backend`.

Run tests from `aurora/` (`cd aurora; ..\.venv\Scripts\python.exe -m pytest tests/...`). From the
repo root the `aurora/` directory shadows the package as a namespace package and imports fail.

## What existed (increment 1)
`ManifestRegistry` (lifecycle, autonomy grants, separation of duties), `ExecutionGuard` /
`GuardSession` (tools, budgets, depth, events, `approve_result`), contract models, schemas.
None of it was reachable from `AgentRegistry` / `Orchestrator`.

## What was added
| Area | Module | Content |
|---|---|---|
| Wiring | `registry.py`, `orchestrator.py`, `agent.py` | `AgentRegistry(manifests=...)` + `get_executable(agent_id)` (runtime agent + ACTIVE manifest whose version equals `agent.version`). `Orchestrator(..., governance=GovernanceConfig(guard, tenant_id, project_id, ...))` routes execution through `ExecutionGuard.authorize`. `AgentContext.session` (optional) exposes the `GuardSession` to agents. |
| Autonomy | `execution_guard.py` | `GuardSession.check_proposed_actions` / `AutonomyExceeded`; `GuardSession.emit` public. |
| Trust | `trust.py` | `VerificationRequest`, `Verdict`, `VerifierResult`, `GateDecision`, `Verifier` Protocol, `TrustGate`, `EvidenceVerifier` (adapter reusing `DeploymentGate` + any `VerificationProvider` such as `TVCPVerifier`). |
| Release | `release.py` | `ReleaseController(require_trust=True)` + `release(..., trust_decision=...)`. |
| Tools | `tool_gateway.py` | `ToolGateway`, `ToolDefinition` (+ sha256 definition hash), pins, per-tenant allow-list, global/per-tenant kill switch. |
| Taint | `taint.py` | `Provenance`, `Tainted`, `derive`, `Allowance`, `TaintPolicy`. |
| Contract | `agent_contract.py` | New `EventType`s: tool.called/result/failed, killswitch.changed, injection.blocked, autonomy.exceeded. |
| Schemas | `contracts/json-schemas/` | Regenerated (AgentExecutionEvent changed) + `ToolDefinition`, `VerificationRequest`, `VerifierResult`, `GateDecision` (13 files). |
| Tests | `tests/test_agent_platform_inc2.py` | 49 tests incl. 9 AgentDojo-style injection scenarios. |

## Enforced in the governed flow
ACTIVE-only; task `permissions` must be a subset of manifest `tool_permissions` (else BLOCKED);
tools via `session.use_tool` limited to those; steps/cost/depth budgets; timeout is **pre-emptive**
(`asyncio.wait_for`); proposed actions in `result.metadata["proposed_actions"]` above the
manifest's `autonomy_level` fail the task; orchestrator never marks output approved (agents cannot
approve; `approve_result` and `TrustGate` refuse agent/producer approvers).

## Behaviour changes
- None for existing callers: governance is opt-in. `Orchestrator(registry, tasks)` and
  `AgentRegistry()` behave exactly as before (existing tests pass unchanged). **Ungoverned mode
  remains the default and bypasses all of the above**; backend must pass `governance=`.
- In governed mode: refusals set task status BLOCKED (error `refused: ...`); runtime violations set FAILED.
- `ReleaseController.release` gains an optional kwarg; default `require_trust=False` = old behaviour.
- `AgentExecutionEvent.type` enum grew (additive schema change).

## Trust gate semantics (ADR-0006)
Allowed only if every required verifier is present and every registered verifier returns ALLOW.
Missing verifier, timeout, exception, malformed/mismatched result, INCONCLUSIVE => not allowed
(`GateDecision.verdict` reports INCONCLUSIVE only when nothing denied, `allowed` is still False).
Any DENY vetoes; `producer_recommendations` are recorded and ignored. Producer principals cannot
approve and cannot be verifiers. Waivers (ADR-0006) are not implemented.

## Tool gateway call order
emit `tool.called` (arg keys + sha256 of args, never raw values) -> kill switches -> registered ->
tenant allow-list (absent = deny) -> definition hash pin -> taint policy -> manifest/context
allow-list + budgets -> execute -> `tool.result` / `tool.failed`. Denials emit `tool.denied`
(with reason) or `injection.blocked`. Results are returned labelled `TOOL_OUTPUT` (untrusted).

## Injection defence: what it does and does not do
Does: integrity labels (user/system trusted; tool output/retrieved/external untrusted; unlabelled
is treated as untrusted); taint propagates through `derive` and nested containers; untrusted
values cannot select a tool, set arguments a tool declares `security_relevant_args` (recipient,
url, command...), or set `path_args` outside the sandbox, unless an attributed `Allowance`
(optionally restricted to listed values) exists; blocked attempts are audited and not executed.

Does not: it is not CaMeL's interpreter - labels are carried only if the caller (the agent
runtime) labels values and uses `derive`; a runtime that strips labels or invents "user" labels
defeats it. No confidentiality/exfiltration labels: untrusted-influenced data in a permitted
free-text argument (e.g. `body`) can still leak to a permitted recipient. Which args are
security-relevant is declared per tool; an under-declared tool is under-protected. It does not
detect injected text, and does not stop an LLM being misled into poor *data-only* output. Path
check uses realpath of the string only (no TOCTOU protection). Tool hash pinning covers the
definition the gateway sees, not the behaviour of the tool implementation.

## Limitations / follow-ups
- Runtime catalog agents are version `0.1.0` (class default) while `agent_catalog.json` says
  `0.2.0`; governed lookup matches the agent's own version, so catalog manifests will not match
  until versions are aligned (a deliberate fail-closed result; not changed here).
- Registries, kill switches, pins, allow-lists are in-memory; persistence and tenant identity come
  from the backend. Kill-switch state is per process.
- `TrustGate.evaluate_sync` cannot be used inside a running event loop.
- Depth: orchestrator tasks start at depth 0; child spawning is available via the session but
  no orchestrator-level sub-task depth tracking yet.

## Verifier findings on increment 1 (A-items) - status
Tests: `tests/test_agent_platform_hardening.py` (45 tests) unless noted.

| ID | Status | Fix | Test(s) |
|---|---|---|---|
| A1 | Fixed | `step`/`use_tool` reject NaN/inf/negative/bool/str cost (`ValueError`), state untouched | `test_a1_*` |
| A2 | Fixed | spend is debited up the whole parent chain (`GuardSession.parent`); a child's limits are the remaining budget; no "min 1 step" floor | `test_a2_*` |
| A3 | Fixed (advisory) | new `principals.py`: NFKC + invisible-char strip + casefold; agent kind in any spelling, any registered agent id, empty/non-str all count as agents; used by registry, `approve_result`, `ExecutionGuard.approve_result`, `AgentResult`. Principals are still strings: real identity must come from the backend auth layer | `test_a3_*` |
| A4 | Fixed | all contract models `frozen=True`; registry deep-copies on register/get/get_executable; guard snapshots the request. Nested lists/dicts of a *copy* remain mutable but cannot affect the registry | `test_a4_*` |
| A5 | Fixed | `max_autonomy_level` is a hard ceiling for autonomy and grants (behaviour change: an L3 agent needs `max_autonomy_level=L3` too) | `test_a5_*` |
| A6 | Fixed | autonomy change after validation resets to REGISTERED; approval is bound to a manifest digest re-checked at activate/get_executable; level validated via `AutonomyLevel()` | `test_a6_*` |
| A7 | Partly fixed | child requests are only accepted if minted by `spawn_child` (single-use, content-compared), so depth/limits cannot be forged for children; optional `ExecutionGuard(requester_policy=...)` for roots. A *root* request's `requested_by`, `tenant_id` and depth 0 remain caller claims until the backend authenticates them; no per-tenant registry | `test_a7_*` |
| A8 | Fixed (cooperative) | session timeout = min(context, manifest `timeout_seconds`); time re-checked on completion; the orchestrator already pre-empts with `asyncio.wait_for`. `ExecutionGuard.run` itself (sync runtime) cannot interrupt a running call | `test_a8_*` |
| A9 | Fixed | `run()` catches all exceptions: FAILED event + generic `runtime_error` result | `test_a9_*` |
| A14 | Fixed | `allow_inf_nan=False` on `cost_budget`, `timeout_seconds`, `ResultUsage.cost` | `test_a14_*` |
| A13 | Fixed | schemas regenerated; `test_exported_schemas_current` passes | `tests/test_agent_platform.py::test_exported_schemas_current` |
| A10, A11, A12 | Not fixed (not in requested scope) | `GuardSession.emit` is still public; no grant revoke/expiry; catalog loader docstring | - |

Behaviour changes from these fixes: contract models are immutable; `get()`/`get_executable()` return
copies; a manifest changed after approval is not executable; guard refuses forged child requests;
`approve_result` now rejects more principals; `AgentResult(approved_by=<any agent-like>)` is invalid.
