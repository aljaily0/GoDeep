# ADR-0009: Software Engineering Center architecture

- Status: Proposed
- Date: 2026-12-14
- Relates to: ADR-0005 (execution contract), ADR-0006 (independent trust plane), ADR-0007 (autonomy), ADR-0008 (aurora vs backend); research 02/03/04 (Agentless, OpenHands, SWE-agent)

## Context
Phase 3 unifies the existing Software Factory (`backend/app/software_*.py`) with the governed runtime. Research says: integrate, do not build, the coding agent; default to a fixed Agentless-style localize -> repair -> validate pipeline; run any free-form agent (OpenHands / SWE-agent class) only as an untrusted worker in a sandbox; accept nothing without evidence.

## Decision
1. **Kernel-side pipeline in `aurora`** (`swe_*` modules). The kernel chooses every step; the worker fills only the "repair" slot.
   - localize: deterministic, from failing-test / traceback text (`swe_localize`).
   - repair: delegated to a `CodingWorker` (Protocol) through the governed `swe_repair` tool.
   - validate: deterministic `trust.Verifier`s -> `TrustGate` -> signed `GateDecision`.
2. **Workers are untrusted, pluggable adapters.** They see a read-only `WorkerContext` (file contents copied from a snapshot, never the repository path) and return a `PatchProposal`. Shipped: `PatchReplayWorker` (deterministic reference), `OpenHandsWorker` (integration boundary: NOT_CONFIGURED / UNAVAILABLE unless an endpoint and transport are supplied; never fabricates output). A worker's identity and model family are recorded for verifier-independence checks; a proposal whose identity does not match the invoked worker is discarded.
3. **All output is untrusted.** Failure text is labelled EXTERNAL, tool results TOOL_OUTPUT, diffs EXTERNAL. Untrusted values may be data only: they never select tools, commands, worker ids or paths outside the snapshot (enforced by `TaintPolicy` in the `ToolGateway`; the kernel selects tools with SYSTEM provenance).
4. **Changes are delivered as patches + evidence**, never as in-place edits. The real repository is only read (snapshot copy); patches are applied to throwaway copies. `EvidenceBundle` carries per-verifier items with digests, the base tree digest, the proposal digest (= `GateDecision.subject_digest`) and a bundle digest.
5. **Autonomy**: only L1 (sandbox; evidence only) and L2 (branch + PR) exist for this center; `WorkOrder` rejects L0/L3/L4. `evaluate_delivery` decides, but never performs, `open_pr` (needs fresh verifiable ALLOW bound to the proposal + L2) and `merge` (additionally a digest-bound, signed `HumanApproval` from a non-agent who is not the producer). The pipeline never pushes, merges or deploys.
6. **No ungoverned path.** The pipeline runs as registered agent `swe_center` under `ExecutionGuard` (manifest lifecycle, requester policy, per-task/tenant ledgers). Snapshot, localize, read, repair, policy check, apply, and test execution are seven tools in the `ToolGateway` (kill switch, tenant allow-list, definition pins, taint, step/time budgets, events).
7. **Deterministic verifiers (all required):** `swe.patch_applies` (proposal = order = snapshot base digest; zero-fuzz apply on a copy), `swe.scope` (no path escape, no CI/secret/policy/VCS files, no test edits unless allowed, declared paths = real paths, allow-list globs), `swe.diff_budget`, `swe.dependency_files`, `swe.tests_pass` (trusted argv from the order, run on a fresh patched copy through a `TestRunner`; the container runner wraps `execution.DockerSandboxRunner`; a non-container runner is refused unless explicitly allowed for fixtures). Verifiers declare a service lineage, never a model family; the producer (`agent:<worker>`) can never be a verifier.

## Mapping of the existing backend Software Factory
| Existing (`backend/app`) | New design |
|---|---|
| `software_repair_cycle` (bounded attempts, provider callback) | Outer retry loop around `SoftwareEngineeringCenter.run`; provider callback becomes a `CodingWorker`; attempt budget = guard ledger |
| `software_repair_provider` / `software_codegen` (OpenAI) | A `CodingWorker` adapter (model output is already treated as untrusted data there) |
| `software_repair_adapter` (apply JSON patch payload) | Replaced by unified-diff `swe_patch.apply_diff` on a copy + verifiers |
| `software_repair_workspace` (staging with allow-list, hashes) | `snapshot_tree` / `tree_digest` (base digest bound into order, proposal, evidence) |
| `software_test_runner` (Docker-only, fail closed) | `TestRunner` port; `DockerTestRunner` over `DockerSandboxRunner` |
| `software_acceptance` / `software_quality_metrics` (evidence-based) | `swe.tests_pass` evidence + `GateDecision`; metrics read `EvidenceBundle` |
| `software_repair_policy/budget/evaluation/history/report/persistence` | Budgets -> guard limits; policy -> `PatchScope`; evaluation -> verifiers; history/report/persistence -> storing `EvidenceBundle` + events (backend adapter) |
| `software_worker` (DB-polled runs) | Backend job that builds a `WorkOrder` and awaits `arun`; stays in `backend` (ADR-0008) |

Migration is incremental and the factory stays unmodified until a facade (`centers/software`) delegates to it: (a) backend registers the `swe_center` manifest and tools, (b) wraps its provider as a worker, (c) persists bundles/decisions, (d) retires its private apply/accept code once golden tests match.

## Consequences
- Positive: one audited path with evidence per change; worker swap needs no pipeline change; injection in test output cannot steer tools.
- Negative: more moving parts; the pure-Python diff engine refuses renames/binaries/mode changes (denied, not approximated).
- Residual risk: `SubprocessTestRunner` is not a sandbox (fixtures only); lineage declarations are configuration, not proof; verifiers share the kernel process; the baseline "test failed before the patch" is not yet verified.
