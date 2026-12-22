# Software Engineering Center - Increment 1

Design: `docs/00-governance/decision-records/ADR-0009-software-engineering-center-architecture.md`. No LLM, no network,
no new dependencies, no git binary. `aurora` imports nothing from `backend`. All changes additive.
Tests: `aurora/tests/test_swe_center.py` (49 tests, throwaway repo in a temp dir).

## Modules
| Module | Content |
|---|---|
| `swe_contract.py` | `WorkOrder`, `PatchScope`, `PatchProposal`, `WorkerIdentity`, `WorkerOutcome`/`WorkerStatus`, `LocalizationResult`, `EvidenceItem`, `EvidenceBundle` (`aurora.swe-contract/v1`, frozen, extra=forbid, digests self-checked). JSON schemas exported by `scripts/export_json_schemas.py` to `contracts/json-schemas/`. |
| `swe_patch.py` | `tree_digest`, `snapshot_tree`, `safe_relpath`, strict unified-diff parser + zero-fuzz `apply_diff` (renames, binary, mode, symlink diffs refused). |
| `swe_localize.py` | Deterministic localizer: path-shaped tokens in failure output kept only if they name an existing regular file inside the snapshot. |
| `swe_workers.py` | `CodingWorker` Protocol, `WorkerContext`, `PatchReplayWorker` (reference), `OpenHandsWorker` + `OpenHandsTransport` seam. |
| `swe_verifiers.py` | 5 deterministic `Verifier`s, `policy_check`, `TestRunner` port, `DockerTestRunner` (over `execution.DockerSandboxRunner`), `SubprocessTestRunner` (NOT a sandbox). |
| `swe_pipeline.py` | `swe_center_manifest`, `SweToolbox` (7 governed tools), `SoftwareEngineeringCenter` (`run`/`arun`), `SweResult`, `evaluate_delivery`. |

## Flow
`guard.authorize` (agent `swe_center`) -> `swe_snapshot` (digest must equal `order.base_tree_digest`, else
`stale_base`, no worker run) -> `swe_localize` -> `swe_read_file` per candidate -> `swe_repair` (worker) ->
verifiers (`swe_policy_check`, `swe_apply_patch`, `swe_run_tests`) -> `TrustGate` (required = all five) ->
signed `GateDecision` + `EvidenceBundle`. Statuses: `allowed`, `denied`, `worker_unavailable`, `stale_base`,
`refused` (guard/registry), `halted` (kill switch, budget, injection block, crash).

## Guarantees (each covered by a test)
- Good patch -> ALLOW, bound digests, real repo untouched, work areas removed.
- DENY: edits test file; path escape (`../`, absolute, drive, nested `..`); CI file; breaks another test; does not fix;
  base digest mismatch; context mismatch; falsely declared paths; dependency file; diff budget; outside allowed globs.
- Test/dependency edits pass only when the order's `PatchScope` allows them.
- `OpenHandsWorker` unconfigured -> `worker_unavailable` (NOT_CONFIGURED), no proposal/evidence; configured without
  transport -> UNAVAILABLE; bad responses -> FAILED; response must state its base digest. Verified like any worker.
- Injection text in failure output: candidates limited to real repo files; only the order's argv is ever run; only
  the seven kernel tools are called; gateway blocks untrusted paths/tool choice/argv (direct tests).
- Governance: kill switch, step budget, missing tenant allow-list, suspended agent, requester policy all stop the run.
- Verifier lineage: verifier principal equal to producer -> DENY; agent verifier principal refused at construction;
  non-container runner refused unless `allow_unisolated_tests=True`; misconfigured Docker image fails closed.
- Delivery: `evaluate_delivery` needs verifiable fresh ALLOW bound to the proposal, L2 order; merge also needs a
  digest-bound `HumanApproval` (non-agent, not producer). L1 is sandbox-only. Nothing is executed.

## Limitations
- Per-task ledger: re-running the same `task_id` shares one step budget (guard behaviour); use fresh task ids per attempt.
- `SubprocessTestRunner` is not isolation; production must supply `DockerTestRunner` with a digest-pinned image
  (not exercised here: no Docker in tests).
- No baseline check that the test failed before the patch; no mutation/flaky-test detection; no secret scanner,
  SBOM, static analysis or dependency scan verifiers yet (Phase 3 follow-ups).
- No repo connector / branch / PR creation: `evaluate_delivery` only decides.
- No real OpenHands transport; model-family independence only matters for ADVISORY verifiers (none yet).
- Diff engine: UTF-8 text only, no renames, zero fuzz. Localizer is traceback-pattern based (several languages by suffix).
- State is in process memory (ledgers, pins, signing key); the signing key is per center unless supplied.
- Pure-Python policy checks run in the kernel process; the Python-level guard is not a hard boundary against hostile
  in-process code.

## Backend next steps
Register `swe_center_manifest()` (human register/validate/approve/activate), build `ToolGateway` +
`SweToolbox.register(...)` with real tenant allow-lists, construct `SoftwareEngineeringCenter(guard, gateway, toolbox,
signing_key=shared)` with `DockerTestRunner`, wrap the existing provider as a `CodingWorker`, build `WorkOrder`s from
authenticated sessions (`requested_by` from JWT), call `await center.arun(...)`, persist `EvidenceBundle` + `GateDecision`,
and gate PR/merge endpoints on `evaluate_delivery`.
