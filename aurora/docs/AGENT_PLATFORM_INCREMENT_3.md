# Agent Platform - Increment 3 (persistence ports, independence, taxonomy, hardening)

Builds on increments 1-2. No LLM, no network, no new dependencies. `aurora` imports nothing from
`backend` (ADR-0008). All API changes are additive; defaults reproduce previous behaviour except
where listed under "Behaviour changes". Tests: `tests/test_agent_platform_inc3.py` (32 tests).

## 1. Version alignment (source of truth = manifest / catalog)
`agent_catalog.json` (and thus the registered manifest) is the source of truth: `0.2.0`. The 17
default agents (`StructuredAgent` subclasses) now declare `version = "0.2.0"`. The base
`Agent.version` default stays `0.1.0` (test/ad-hoc agents). The governed lookup is unchanged: it
still requires `manifest.version == agent.version` and fails closed on any mismatch.
Tests: every default agent is executable in governed mode once its catalog manifest is ACTIVE;
runtime versions equal catalog versions; drift still fails closed; a default agent runs through a
governed `Orchestrator`.

## 2. pytest from the repo root
Cause: `python -m pytest` from the repo root puts the cwd on `sys.path`; the root-level `aurora/`
directory (no `__init__.py`) is found first as a *namespace package*, shadowing the real package
`aurora/aurora/`, so `from aurora.contracts import ...` fails ("unknown location"). (Plain
`pytest` did not add the cwd and was unaffected.) Fix: `pythonpath = ["."]` in
`aurora/pyproject.toml` `[tool.pytest.ini_options]` (pytest's rootdir is `aurora/` because that is
where the config is found), which puts `aurora/` first so the regular package wins. No packages
moved. Verified from root and from `aurora/` (a subprocess test guards it). `backend/pytest.ini`
is untouched.

## 3. Root requesters, A10-A12
- **A7 (root requests).** `ExecutionGuard(requester_policy=..., require_requester_policy=False)`.
  The embedding application **must** supply the policy: aurora cannot authenticate anyone, it
  only enforces what the application asserts. Contract: `Callable[[AgentRequest], bool]`, called
  for root requests only (depth 0, no parent); truthy = allow; an exception = refuse (fail
  closed). Set `require_requester_policy=True` to refuse all root requests when no policy is
  configured (recommended for the backend). Reference implementation
  `StaticRequesterPolicy({"user:alice": {"tenant-1"}, "system:sched": {"*"}})`: requester must be
  listed, must not be an agent principal, and `context.tenant_id` must be in its tenant set. The
  backend should build the mapping/callable from its authenticated session (JWT subject + tenant)
  per request, not from request-body claims.
- **A10.** `GuardSession.emit` is now guarded: it only accepts `EventType.AGENT_NOTE` (new);
  anything else raises `EmitForbidden`. Trusted in-package callers (`Orchestrator`, `ToolGateway`)
  use `_emit`. This stops agents (which hold the session) from forging started/completed/tool/
  budget/kill-switch/injection events; it is not a sandbox against in-process code that
  deliberately calls `_emit`.
- **A11.** `ManifestRegistry.grant_autonomy(..., ttl_seconds=None, expires_at=None)`;
  `revoke_autonomy(agent_id, version, actor, reason="")`; `get_grant`. Expired or revoked grants
  make an agent above the default cap non-executable at the next `get_executable`/`activate`
  (`AutonomyGrantError`). Agents cannot revoke. TTL must be a positive finite number, `expires_at`
  aware and in the future; un-comparable timestamps count as expired. Registry takes an injectable
  `clock` (aware UTC datetimes).
- **A12.** `load_catalog_manifests` docstring now states the real behaviour: strict validation
  (unknown fields / invalid id or version / missing id or version raise), only `name` and
  `domain` defaulted, and duplicate `(id, version)` now raises `ValueError` (new; it previously
  produced silent duplicates that failed later at registration).

## 4. Persistence ports (`aurora/ports.py`)
Protocols: `ManifestStore` (get/put/keys of `ManifestRecord`), `GrantStore`, `KillSwitchStore`,
`ToolPinStore`, `TenantAllowlistStore` (extra, needed for the gateway), `EventSink` (moved here;
still importable from `execution_guard`). In-memory defaults: `InMemory*Store`, `ListEventSink`.
`AutonomyGrant` moved to `ports` (re-exported from `platform_registry`; gains `expires_at`,
`revoked_at`, `revoked_by`, `revoke_reason`, `is_active(now)`). `ManifestRegistry(store=None,
grants=None, clock=utc_now)` and `ToolGateway(sink, policy, *, pins=, allowlists=, kill_switches=)`
depend only on the ports. Stores hold state only; all policy stays in the registry/gateway.
Implementer notes are in the module docstring (tenant scoping, absent = None, registry calls `put`
after every mutation, `get` may return copies). A test runs the registry on a deep-copying
"database" store and a second registry instance ("restart") over the same state; this found and
fixed a stale-record bug in `approve` (re-read after `_move`). A persisted tool pin now also blocks
registering a changed definition after a restart (`ToolDefinitionChanged`).
Not yet ported: the process-local tool objects, `ExecutionGuard._children` (single-use child
tokens), and `GuardSession` counters (budgets are per run, in memory). Kill switches are read per
call from the store, so a DB-backed store gives cross-process kill; its latency is on the hot path.

## 5. Verifier independence (`trust.py`)
New: `VerifierKind` (DETERMINISTIC/ADVISORY), `VerifierLineage(model_family, principal)`,
`VerificationRequest.producer_model_families`, `TrustGate(..., advisory_requires_independence=True)`.
Optional verifier attributes (read with `getattr`; existing verifiers unchanged): `kind`
(default DETERMINISTIC; an unrecognised kind is treated as ADVISORY), `lineage`,
`requires_independence`.
Rules: a verifier whose declared model family (NFKC/casefold) is in the producer's families, or
whose principal is a producer principal, is refused (DENY). If independence is required (flag, or
ADVISORY while `advisory_requires_independence`), unknown verifier lineage, unknown verifier
family, unknown producer families, or a malformed lineage object are refused (fail closed).
Deterministic verifiers run first; advisory verifiers run only if every deterministic verifier
ALLOWed, otherwise a reason "advisory verifiers not run" is recorded. Advisory verdicts can veto
but can never ALLOW alone: at least one deterministic verifier must be configured and allow.
Limitation: lineage is declared by configuration, not proven; a mislabelled verifier defeats it.
Order randomisation and calibration against human labels (research notes) are not implemented.

## 6. Failure taxonomy (`agent_contract.py`)
`FailureMode` (14 MAST modes in 3 classes: `fm_1_*` specification, `fm_2_*` inter-agent
misalignment, `fm_3_*` task verification, plus AURORA modes `aur_policy_violation`,
`aur_injection_blocked`, `aur_resource_exhausted`, `aur_runtime_error`, `aur_unclassified`);
`FailureCategory`; `FailureMode.category`. Optional `failure_mode` on `AgentError` and
`AgentExecutionEvent` (default None). The guard sets only the mechanically determinable AURORA
modes (budget/depth -> resource, refusal/tool denied/autonomy -> policy, injection, crash ->
runtime); MAST modes need a judge or human post-mortem and are never auto-assigned. MAST labels
here are my reading of the taxonomy's 14 names, not a verified copy of the paper's table.
`GuardViolation.failure_mode` class attribute; helper `failure_mode_for_code`.
Schemas regenerated (`AgentError`, `AgentExecutionEvent`, `VerificationRequest` changed).

## API additions
`ports` module (all of the above); `ExecutionGuard(require_requester_policy=)`;
`StaticRequesterPolicy`; `EmitForbidden`; `failure_mode_for_code`; `GuardViolation.failure_mode`;
`EventType.AGENT_NOTE`; `FailureMode`, `FailureCategory`; `AgentError.failure_mode`,
`AgentExecutionEvent.failure_mode`; `ManifestRegistry(store, grants, clock)`, `revoke_autonomy`,
`get_grant`, `grant_autonomy(ttl_seconds, expires_at)`; `AutonomyGrant` new optional fields and
`is_active`; `ToolGateway(pins, allowlists, kill_switches)`; `TrustGate(advisory_requires_
independence)`, `VerifierKind`, `VerifierLineage`, `VerificationRequest.producer_model_families`.

## Behaviour changes
- Default agents report version `0.2.0` (was `0.1.0`).
- `GuardSession.emit` refuses every type except `AGENT_NOTE` (nothing in the repo called it).
- Catalog loader raises on duplicate `(id, version)`.
- Expired/revoked grants make L3+ agents non-executable.
- A root `requester_policy` returning a falsy value or raising now refuses (the latter used to
  propagate the exception out of `authorize`).
- A TrustGate with ADVISORY verifiers and no deterministic one never allows; unknown-lineage
  advisory verifiers are refused by default.
- `ToolGateway` private attributes `_pins`, `_tenant_allow`, `_kill_*` changed to port objects
  (private; no external users found).

## Limitations / follow-ups
- Ports are defined and exercised with in-memory/dict stores only; no PostgreSQL adapter yet
  (belongs in `backend`, mapping `ManifestRecord`/`AutonomyGrant` to tables; concurrency and
  transactions - e.g. compare-and-swap on state transitions - are the adapter's responsibility;
  the registry does read-modify-write without locking).
- Root requester identity is still asserted by the embedding app; autonomy grants/revocations
  rely on string principals until the typed Principal is wired.
- `ExecutionGuard._children` and live budgets remain per process.
- `EvidenceVerifier` declares no lineage (deterministic by default).
- Waivers (ADR-0006) and orchestrator-level child depth tracking remain unimplemented.
- The stray `aurora/aurora/aurora/agent_factory.py` was left untouched.

---

# Addendum - fixes for the Increment 2 verifier review (`docs/03-validation/increment-reviews/INCREMENT_2_REVIEW.md`)

Reproduction on current code before fixing (verifier probes `a_probe1/2`): I2A-1 (`Agent:x`,
` agent:x`, `AGENT:x` accepted by kill switch / allow-list), I2A-5 (SUSPENDED agent ran
ungoverned) and the SystemExit/CancelledError escape from `TrustGate` reproduced. The rest were
code-confirmed and are covered by tests in `tests/test_agent_platform_inc3_fixes.py` (52 tests).
I did not run the new tests against the pre-fix code, so for items other than those three the
tests are regression guards whose failing-before status is not demonstrated.

| ID | Fix |
|---|---|
| I2A-1 | `ToolGateway` admin ops, `Allowance`, `TrustGate` approver all use `principals.is_agent_principal` (normalising; accepts typed `Principal`; non-str/empty refused). `ToolGateway(known_agent_ids=)` also refuses registered agent ids. New `ToolGateway.caller()` -> `ToolCaller`, a read-only call-only facade without admin methods, policy or stores: give agents this, keep the gateway for operators. Note `TaintPolicy.allowances` stays a public list on the policy object, so do not hand agents the gateway or policy. |
| I2A-2 | producer / approver / verifier-id / lineage-principal comparisons use `normalize_principal`. |
| I2A-3 | `GuardSession.steps/cost/allowed/parent/limits/depth/request/manifest` are read-only properties (assignment raises `AttributeError`). Private names / `object.__setattr__` remain reachable to deliberately hostile in-process code. |
| I2A-4 | `authorize` re-validates the whole request (`AgentRequest.model_validate(req.model_dump())`) so `model_construct` / `model_copy(update=)` NaN/negative values raise `ContextViolation`; cap comparisons are NaN-safe (`not (x <= cap)`). |
| I2A-5 | `Orchestrator` without `governance` but with `AgentRegistry(manifests=...)` attached now returns task BLOCKED (`refused: manifest registry attached...`). Without manifests: unchanged. |
| I2A-6 | `Tainted(...)` inherits the worst provenance of any untrusted `Tainted` inside its value (nested or dict keys), so `user(untrusted)` stays untrusted; dict keys are inspected; `is_trusted` of an empty container is False (no vacuous trust), so `derive(x, [])` is untrusted. |
| I2A-7 | `GateDecision` validates coherence (`allowed=True` needs verdict ALLOW, no reasons, all results ALLOW) and carries `decided_at` + `signature` (HMAC-SHA256 with a per-gate random key, or `TrustGate(signing_key=)` to share across processes). `TrustGate.verify_decision(decision, max_age_seconds=300)`. `ReleaseController(trust_gate=, trust_max_age_seconds=300)`: with `require_trust=True` a decision is honoured only if the gate verifies it; without a `trust_gate` it is refused (behaviour change). Key is in process memory; no key rotation. Policy version is covered by the signature but not compared to an expected value. |
| I2A-8 | Late results (elapsed > timeout) are DENY even if the verifier blocked the loop (a blocking verifier still cannot be interrupted, only its answer discarded; use executors/processes for a hard deadline). `SystemExit`, `GeneratorExit`, verifier-raised `CancelledError` become DENY; `KeyboardInterrupt` and genuine cancellation of the gate itself still propagate. Non-finite / non-positive / bool timeouts rejected at construction. |
| A7 | Guard-level ledgers: `ExecutionGuard(per_task_ledger=True, tenant_budgets=None)`. All root sessions with the same `(tenant_id, task_id)` share one steps/cost account (cap = first request's limits), so re-minted roots cannot reset the budget (probe: 9.0 spent vs 1.0 -> now refused). `tenant_budgets={tenant: ExecutionLimits}` adds a tenant-wide cap across task ids and refuses unlisted tenants. A caller that varies `task_id` evades the per-task ledger: the embedding app must supply `tenant_budgets` (and mint task ids itself). In-memory, per process, unbounded growth of ledger keys. |

Not addressed (Low, out of the listed scope): I2A-9 (Mn/Lo normalisation - Integration agent's
`principals.py`), I2A-10 (tool cost), I2A-11 (serialisation before kill switch), I2A-13.

## Test results (after these fixes)
- `cd <repo root>; .venv\Scripts\python.exe -m pytest aurora/tests -q`:
  **1 failed, 247 passed, 5 skipped**. The single failure is
  `tests/test_principals_typed.py::test_invisible_characters_do_not_evade_agent_detection[ágent:x]`
  in the Integration agent's file (combining-mark normalisation in `principals.py`, owned by that
  agent and in progress); it is unrelated to the changes above.
- `cd aurora; ..\.venv\Scripts\python.exe -m pytest -q`: same result (1 failed, 247 passed, 5 skipped).
- All other aurora test files, including the pre-existing 188 and the 52 new tests: pass.
- Schemas regenerated (`GateDecision` gained `decided_at`, `signature`).

---

# Addendum 2 - fixes for the Increment 3 verifier review (`docs/03-validation/increment-reviews/INCREMENT_3_REVIEW.md`)

Tests: `tests/test_agent_platform_inc4.py` (36 tests). Not demonstrated failing against the pre-fix
code (the verifier's probes were not re-run); they are regression guards for the behaviours below.

| ID | Fix |
|---|---|
| I3A-1 | `gateway.caller(selected_by=None, sandbox_root=None)` binds both at creation; `ToolCaller.call(session, tool, args)` has no such parameters (passing them is a `TypeError`). `call` is a closure: no bound method, no `__self__`, no `_call` attribute. Closure cells still reference the gateway for hostile in-process code (hygiene only). The unbound default is "tool selected by unlabelled input" = untrusted. API break for callers that passed these per call: `swe_pipeline._call` now builds a facade per call with `selected_by=SYSTEM` and the workspace `sandbox_root`; `tests/test_swe_center.py` adapted accordingly. |
| I3A-3 | A supplied non-allowed decision now always blocks, even with `require_trust=False`. `GateDecision` gains `decision_id`, `tenant_id`, `subject_kind`, `approver`, `producer_principals` (all in the HMAC). `ReleaseController` verifies tenant (new `release(..., tenant_id=)`, mandatory with `require_trust`), optional `expected_policy_version`, approver vs `HumanApproval.approver`, and consumes the decision id once via `decision_ledger` (new `ports.DecisionLedger` / `InMemoryDecisionLedger`; consumed only when every other check passed, so a retry after fixing e.g. the approval still works). Replays are refused ("already used"). The default ledger is per controller instance and in memory; share a DB-backed ledger across processes. |
| I3A-4 | `TrustGate(signing_key=)` must be >= 32 bytes. No key id / rotation yet; `gate._sign` is still callable in-process. |
| I3A-2 | `taint._leaves` recurses through Mapping, list/tuple/set/frozenset/deque, dataclasses and pydantic models; primitives (str/bytes/numbers/enum/paths/dates/uuid/decimal) are leaves; any other object is `_Opaque` and never trusted. A trusted label over opaque content is downgraded to EXTERNAL (fail closed, visible as `InjectionBlocked` rather than a crash). Not fixable in-process and documented: `user(unwrap(t))`, `user(str(t.value))`, `dataclasses.replace(t, provenance=USER)`, `object.__setattr__`; keep `user()/system()` out of agent code. |
| I3A-6 | `normalize_principal` applies a built-in confusables skeleton after NFKD+casefold (Cyrillic, Greek, Latin small-caps/extended look-alikes of a-z; colon look-alikes U+2236, U+0589, U+A789, U+02D0 ...; U+FFFC treated as invisible). `is_agent_principal` now treats "agent" followed by any non-alphanumeric separator as an agent (`agent|x`, `agent-x`, `agent x`, `agent\x`) - fail closed, so ids like `agent-smith` are classed as agents. Not a full UTS#39 table; use typed `Principal` (ASCII-only ids) for admin identities. |
| I3A-7 | `Principal.id` validated with `fullmatch` (no trailing newline); `tenant_id` must be non-empty, already stripped and printable. |
| I2A-11 / I3A-5 | Kill switch is checked before `args` is touched; unserialisable arguments are denied with an audited `tool.denied` (`ToolBlocked`); arguments are hashed without calling user `__str__` (objects render as `<TypeName>`). Event sequence is unchanged for normal calls (one `tool.called`). |
| I2A-10 | `ToolDefinition.cost` (finite, >= 0, default 0, part of the pinned hash only when non-zero so existing hashes are unchanged) is charged through `session.use_tool(name, cost)` on every call. |
| I2A-13 (part) | The guard's child-token map is bounded (10 000, oldest evicted). Task error text still includes the exception message. |

Not done: I3A-8 (verifier independence is declarative: documented), the I2A-13 task-error leak.

## Test results (round 4)
- `<repo root>; .venv\Scripts\python.exe -m pytest aurora/tests -q`: **332 passed, 6 skipped** (includes the SWE center tests and all earlier suites; the earlier failing principals test now passes).
- `cd aurora; ..\.venv\Scripts\python.exe -m pytest tests/test_agent_platform_inc4.py -q`: 36 passed.
- JSON schemas regenerated (`GateDecision`, `ToolDefinition`).
