# Engineering Execution and Task Journey (Phases 4 + 5)

Status: contract v1, frozen on 2026-12-23 by the lead architect before parallel implementation.
Builds on [ENGINEERING_INTELLIGENCE.md](ENGINEERING_INTELLIGENCE.md) (Phase 3) and
[TASK_LIFECYCLE_PERSISTENCE.md](../data-architecture/TASK_LIFECYCLE_PERSISTENCE.md) (Phase 1).

## 1. Baseline (verified on HEAD b303601)

| Area | What exists | Decision |
|---|---|---|
| Task lifecycle | `task_lifecycle.py`: 12 journey states, one TRANSITIONS table, CAS `transition`, `record_event`, audit and outbox in the same transaction; engineering guard `ENGINEERING_OPERATIONS` | Extend: new operations and three new transitions. No second state machine. |
| Phase 3 analysis | Workflow `engineering_analysis/1`, plan artifacts, plan approval via EnterpriseApproval, `POST .../execution-requests` creates `engineering.execution_request` (status `pending_execution_phase`) and consumes the approval; task stays APPROVED | The execution request is the authorization record that Phase 5 consumes. |
| `swe_*` pipeline (aurora) | `SoftwareEngineeringCenter`: unified-diff parser/applier (strict, all-or-nothing, path and symlink safe), snapshot copy workspace, `DockerSandboxRunner` (`--network=none --read-only --cap-drop=ALL no-new-privileges pids 128 mem 1g cpus 1 user 65532`, image pinned by digest, fail closed when Docker is missing), deterministic verifiers (applies, scope, budget, dependency files, tests_pass, secret_scan, dependency_sbom, static_analysis), TrustGate with a non-agent verifier principal. No production caller, no LLM worker (only `PatchReplayWorker`; the OpenHands port has no transport). | Preferred foundation. Reused as-is; a new gateway-backed `CodingWorker` is added. |
| Backend Software Factory | Legacy `/api/companies/{id}/software-projects`, `software_worker.py` writes NEW files only under a workspace, template planner, image `python:3.12-slim` NOT pinned, worker not in docker-compose, does not use `swe_*` | Not used and not extended (it would be a third execution system). Left untouched. |
| Artifacts | `execution_artifacts` (content in DB, UNIQUE(execution_id, kind), append-only, tenant-scoped, classification-gated reads) | Reused for every execution artifact. |
| Events | `task_events` per task (seq), `GET /tasks/{id}/events` without pagination; outbox relay to Redis with dead-lettering; no SSE anywhere | Timeline reuses `task_events`; the events route gains optional `after_seq`/`limit`. The UI polls. |
| Kill switch, budgets | Tenant kill switch (fail closed), gateway budget ledger (`budget_exceeded` = 429) | Checked before every write-capable activity. |
| Frontend | Next 14 + React 18, no UI library, global `au-*` CSS, Dark Sovereign tokens, ar/en dictionaries with a parity test, RFC 9457 `ApiProblemError`, polling hooks, vitest on pure logic only, no engineering UI | New `/enterprise/engineering` workspace inside the existing EnterpriseFrame; hand-written diff view; no new dependency. |
| Model providers | `openai_adapter` only; no key in this environment | Real code generation cannot be exercised here. Reported as a documented gap, never as a pass. |
| Sandbox image | `mirror.gcr.io/library/python@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34` available locally | Image of the `python-unittest` profile. |

## 2. Governed flow

```
APPROVED plan + engineering.execution_request (Phase 3)
  -> POST /engineering/tasks/{id}/executions          (authorization re-check, kill switch, budget)
  -> workflow engineering_execution/1 (durable, leased, resumable)
       exe.authorize          APPROVED  -> EXECUTING      op execution_started
       exe.prepare_workspace  git clone --no-local --no-hardlinks into an isolated run dir, branch aurora/task-<t>-exec-<e>
       exe.generate           AI Gateway purpose engineering_codegen -> structured change set -> unified diff (deterministic)
       exe.validate_patch     structure, paths, symlinks, sizes, binary, deletions, plan scope
       exe.build_test         swe_* center: apply on a fresh copy, run profile build + tests in the Docker sandbox,
                              secret scan, dependency files, static analysis      EXECUTING -> VERIFYING  op verification_started
       exe.verify             independent verifier: re-applies on a new copy, re-runs tests in a separate container,
                              checks scope, plan coverage, digests, secrets; writes a VerificationRecord
       exe.finalize           apply once to the isolated checkout, git write-tree -> result tree id (NO commit, NO push)
       -> execution status succeeded, journey stage AWAITING_REVIEW (task stays VERIFYING)
  -> POST /engineering/tasks/{id}/result/accept    VERIFYING -> COMPLETED   op result_accepted
     POST /engineering/tasks/{id}/result/reject    VERIFYING -> REJECTED    op result_rejected
  any failure -> exe.fail  EXECUTING|VERIFYING -> FAILED  op execution_failed (stable code)
  cancel      -> POST /engineering/executions/{eid}/cancel  EXECUTING|VERIFYING -> CANCELLED op execution_cancelled
```

Nothing is merged, pushed, committed to the source repository or deployed. The source repository is only read.

## 3. Lifecycle extension (`backend/app/task_lifecycle.py`)

- New `ENGINEERING_OPERATIONS`: `execution_started`, `verification_started`, `execution_failed`, `execution_cancelled`,
  `result_accepted`, `result_rejected`.
- New transitions: `VERIFYING -> REJECTED`, `VERIFYING -> CANCELLED`, `EXECUTING -> FAILED` (exists), `VERIFYING -> FAILED`
  (exists). Nothing else changes.
- `tasks.status` values are not changed.

## 4. Journey stage contract (backend-authoritative, `backend/app/engineering_journey.py`)

`stage_for(task, analysis_execution, execution, workflow_stage) -> str`, one of:

`request_created, analyzing, context_collection, planning, plan_validation, awaiting_approval, approved,
execution_queued, executing, build_and_test, independent_verification, awaiting_review, completed, rejected, failed,
cancelled`.

| journey_state | extra condition | stage |
|---|---|---|
| CREATED | - | request_created |
| ANALYZING | workflow stage `eng.collect_context` | context_collection |
| ANALYZING | otherwise | analyzing |
| PLANNING | workflow stage `eng.persist_plan` / `eng.verify_plan` | plan_validation |
| PLANNING | otherwise | planning |
| AWAITING_APPROVAL | - | awaiting_approval |
| APPROVED | execution row exists and status running, no events yet | execution_queued |
| APPROVED | otherwise | approved |
| EXECUTING | workflow stage `exe.build_test` | build_and_test |
| EXECUTING | otherwise | executing |
| VERIFYING | execution status succeeded | awaiting_review |
| VERIFYING | otherwise | independent_verification |
| COMPLETED / REJECTED / FAILED / CANCELLED / EXPIRED | - | completed / rejected / failed / cancelled / failed |

The frontend never computes the stage and never decides an action; it renders `stage`, `stages[]` and
`available_actions[]` from the journey response.

## 5. HTTP contract (all under `/api/v1/organizations/{org}`, RFC 9457 errors, `X-Correlation-ID` echoed)

Existing routes reused unchanged: `POST /engineering/requests`, `GET /engineering/tasks/{tid}/plans[/{v}]`,
`GET /engineering/tasks/{tid}/context`, `POST /engineering/tasks/{tid}/plans/{v}/approve|reject|request-changes`,
`POST /engineering/tasks/{tid}/execution-requests`, `GET /engineering/tasks/{tid}/execution-request`,
`GET /engineering/repositories`.

Changed (backward compatible): `GET /tasks/{tid}/events?after_seq=<int>&limit=<1..200>` returns
`{items, next_after_seq}`; without parameters it behaves exactly as before (all items, `next_after_seq` added).

New:

| Method and path | Permission | Notes |
|---|---|---|
| `GET /engineering/tasks?cursor&limit&stage` | tasks.read | Engineering tasks only, newest first: `{items: [JourneySummary], next_cursor}` |
| `GET /engineering/tasks/{tid}/journey` | tasks.read | `Journey` (below) |
| `POST /engineering/tasks/{tid}/executions` | tasks.update | Idempotency-Key required. 202 `{execution_id, task}`. 409 `execution_request_missing`, `execution_already_started`, `plan_version_stale`, `repository_revision_changed`, `execution_profile_unavailable`; 503 `kill_switch_active`, `engineering_executor_disabled`; 429 `budget_exceeded` |
| `GET /engineering/tasks/{tid}/executions` | tasks.read | `{items: [Execution]}` |
| `GET /engineering/executions/{eid}` | tasks.read | `Execution` |
| `POST /engineering/executions/{eid}/cancel` | tasks.update | Reason required. 202. Idempotent (second call returns the same state) |
| `GET /engineering/executions/{eid}/changes` | tasks.read (+ classification rule) | `{base_commit, branch, result_tree, diff_sha256, files: [{path, change: added/modified/deleted, additions, deletions, plan_step_ids}], diff}` |
| `GET /engineering/executions/{eid}/checks` | tasks.read | `{profile, build, tests, static_analysis, secret_scan, dependency_scan, gate}`; each check `{status: passed/failed/skipped/unavailable/error, summary, output_excerpt, findings}` |
| `GET /engineering/executions/{eid}/verification` | tasks.read | `{verdict: pass/fail/inconclusive, verifier, findings, evidence, verified_at}` |
| `POST /engineering/tasks/{tid}/result/accept` | tasks.approve | Body `{execution_id, diff_sha256, comment}`; requires verification pass and a human reviewer. 409 `verification_not_passed`, `result_digest_mismatch` |
| `POST /engineering/tasks/{tid}/result/reject` | tasks.approve | Body `{execution_id, reason}` |

Artifact content keeps the Phase 1 rule: classification other than public/internal needs `agents.manage`;
cross-tenant ids return 404.

### Response shapes

```
JourneySummary = {task_id, title, stage, journey_state, repository: {id, name}, updated_at, plan_version|null,
                  latest_execution_id|null}
Journey = JourneySummary + {
  request: {text, requested_by, created_at},
  stages: [{key, status: done/current/pending/failed/skipped, at|null}],
  analysis: {execution_id, status, workflow_stage, error|null} | null,
  interpretation: {...} | null,                    # sanitized model interpretation
  plan: {version, status, digest, validation: {valid, issues}, approval: {id, status, decided_by, decided_at}|null} | null,
  execution_request: {artifact_id, plan_version, status} | null,
  execution: Execution | null,
  review: {decision: accepted/rejected, by, at, comment} | null,
  available_actions: [approve_plan, reject_plan, request_changes, create_execution_request, start_execution,
                      cancel_execution, accept_result, reject_result, reanalyze],   # already filtered by permission and state
  stale_after_seconds: 5 }
Execution = {execution_id, task_id, status: queued/running/succeeded/failed/blocked/cancelled, stage, error|null,
             agent: {id, version}, verifier: {principal}, profile: {id, image}, sandbox: {runtime: docker,
             network: none, cpus, memory, pids, timeout_seconds}, started_at, completed_at|null,
             elapsed_seconds, model: {provider, model, prompt_version}|null, usage: {tokens, cost}|null,
             plan_version, plan_digest, base_commit|null, result_tree|null, warnings: []}
```

No progress percentage exists anywhere: `stage` and the list of finished steps are the progress.

## 6. Events (task_events operations, safe display payload in `details`)

`execution_started, workspace_prepared, code_generated, patch_validated, build_completed, tests_completed,
security_scanned, verification_started, verification_completed, result_ready, execution_failed, execution_cancelled,
result_accepted, result_rejected`. Each carries `execution_id` and only ids, digests, counts, statuses and codes:
never source code, prompts, model text or log output. Outbox: `aurora.engineering.execution.started.v1`,
`.completed.v1` (status in payload), `aurora.engineering.result.reviewed.v1`.

## 7. Artifacts (kind, one per execution, append-only)

`engineering.exec.workspace`, `engineering.exec.proposal` (diff + provenance: model, prompt version, usage),
`engineering.exec.patch_validation`, `engineering.exec.checks`, `engineering.exec.verification`,
`engineering.exec.result`. Logs are redacted (`swe_scan.redact_output`) and truncated before storage.

## 8. Kernel interface (`aurora/aurora/engineering/execution/`, owned by the kernel engineer)

```
profiles.py   ExecutionProfile(id, language, versions, image, build_command, test_command, dependency_install="none",
              network="none", cpus, memory, pids, timeout_seconds, output_limit_chars, known_limitations)
              PROFILES: {"python-unittest": ...}; get_profile(id) -> ExecutionProfile (raises ProfileUnavailable)
workspace.py  prepare_workspace(source, commit, workspace_root, *, task_id, execution_id) -> PreparedWorkspace
              (idempotent per execution); finalize_result(ws, diff) -> {"result_tree", "files"} (applies once);
              cleanup(ws); WorkspaceError(code)
codegen.py    CODEGEN_PURPOSE = "engineering_codegen"; CODEGEN_AGENT_ID; CODEGEN_PROMPT_VERSION; CHANGESET_SCHEMA;
              GatewayCodingWorker(gateway, CodegenContext) implements swe_workers.CodingWorker;
              build_unified_diff(base_files, changes) -> str
scope.py      scope_from_plan(plan_doc) -> PatchScope; plan_coverage(plan_doc, changed_paths) -> findings
runner.py     run_checks(...) -> ChecksOutcome   (wraps SoftwareEngineeringCenter + DockerSandboxRunner)
result_verifier.py  verify_result(...) -> ResultVerification (independent principal service:engineering-result-verifier,
              separate container, refuses agent principals)
workflow.py   engineering_execution_workflow, EXECUTION_WORKFLOW_NAME = "engineering_execution/1"
```

The kernel never imports `backend/` (ADR-0008). Every external effect (Docker, git, gateway) is injectable for tests.

## 9. Security rules (acceptance blockers if violated)

1. Execution only for an APPROVED task whose latest approved plan version and digest equal the execution request, whose
   repository revision is unchanged, with the kill switch off and the repository's `execution_profile` set.
2. The model output is data: its paths are re-validated, its diff is rebuilt deterministically, commands come only from
   the server-side profile, never from the model or the plan.
3. Sandbox: Docker with no network, read-only root, all capabilities dropped, no-new-privileges, non-root user, pids, CPU,
   memory and time limits, output cap, no Docker socket, image pinned by digest, unique container per run, cleanup.
   Docker is NOT a complete isolation boundary; production activation stays disabled
   (`AURORA_ENGINEERING_EXECUTOR` = 0 by default) until a stronger runtime (gVisor/Kata/microVM) is chosen.
4. The producer (`agent:engineering-codegen`) never verifies; verification is a non-agent service principal; result
   acceptance is a human user with `tasks.approve`.
5. Retries are idempotent by (execution, artifact kind); a patch is applied to the isolated checkout at most once.

## 10. Data and configuration changes

- Migration `0046_engineering_execution`: nullable `engineering_repositories.execution_profile` (String 40, NULL = execution
  refused). Set through the existing repository registration route (admin permission) with an optional
  `execution_profile` field validated against `PROFILES`. No other table is added: executions are
  `kernel_agent_executions` rows (`agent_id = engineering-executor`, status adds `cancelled`), history is
  `workflow_history_events`, artifacts are `execution_artifacts`, the verdict is a `verification_records` row.
- Settings: `AURORA_ENGINEERING_EXECUTOR` (`0`/`1`, default `0`), `AURORA_ENGINEERING_WORKSPACE_ROOT` (must exist, must
  not be inside any repository root), `AURORA_ENGINEERING_DOCKER` (docker CLI path, default `docker`).
- AI Gateway: new task-scoped purpose `engineering_codegen` (deny by default until a tenant policy allows it).

## 11. Execution profiles

| id | Language | Image | Build | Test | Network | Limits | Known limitations |
|---|---|---|---|---|---|---|---|
| python-unittest | Python 3.12 | python@sha256:7032...8a34 | `python -m compileall -q .` | `python -m unittest discover -v` | none | 1 CPU, 1 GiB, 128 pids, 300 s, 20 000 chars | No dependency installation (no network); pytest projects are not supported |

Other languages listed in the directive are NOT supported in this phase and are refused with
`execution_profile_unavailable`.

## Local model timeout, long-running execution and cancellation

* **Per-purpose timeout ceiling** (`PurposeSpec.max_timeout_seconds`, kernel `ai_gateway/purposes.py`, enforced in
  `gateway._prepare_policy`): 300 s for every purpose; only `engineering_codegen` may use up to 600 s
  (`ABSOLUTE_MAX_TIMEOUT`, also validated when a spec is constructed). A larger value is `request_invalid` (`timeout_seconds`).
* **Configuration**: `AURORA_AI_CODEGEN_TIMEOUT_SECONDS` (30..600, default 300) is used only by the code-generation activity;
  interpret/plan keep `AURORA_AI_LOCAL_TIMEOUT_SECONDS` (30..300). Defaults are unchanged; raise the value only with measured
  evidence for the actual model and hardware - a longer timeout does not replace model-quality or hardware evaluation.
* **No retry on timeout** for `engineering_codegen` (`retry_on_timeout=False`): one attempt, then the task fails safely with
  `provider_error` (the termination reason `timeout` is in the evidence). Other purposes keep the bounded retry (MAX_RETRIES=2).
  There is never a fallback to an external provider: engineering purposes are LOCAL-ONLY (routing unchanged).
* **Where inference runs**: never inside a request handler's response path. The start route returns 202 and schedules
  `advance_in_background` (FastAPI background task, after the response); the `engineering_worker` advances/recovers any run.
  The model call happens in the `exe.generate` activity of the workflow.
* **Cancellation** (`POST /executions/{id}/cancel`, generic task cancel, kill switch): the DB state change makes every later
  activity stop (`stop_reason`); `after_stop` force-removes `aurora-job-*` containers of the execution
  (`kill_execution_containers`) and deletes the workspace; the running sandbox container is killed by its cancel poll. For an
  in-flight inference the generate activity runs the gateway call in a worker thread and polls the cancel check;
  on cancel it sets the gateway `CancelToken` (the local adapter closes its HTTP client, which aborts the socket), abandons the
  thread and raises `ExecutionCancelled`. A late result is discarded (gateway re-checks the token; nothing is stored).
  Not interruptible: the model server process (Ollama etc.) may keep computing until it notices the closed connection.
* **Evidence**: one `inference_recorded` task event per execution (and audit/outbox entry): purpose, provider, model,
  model_version, timeout_seconds, duration_ms, termination (`ok|timeout|cancelled|provider_error|denied`), token usage.
  No prompt or response content.
* **Limits**: sandbox containers 1 CPU / 1 GiB / 128 pids / 300 s per command, no network (profile `python-unittest`);
  output token cap per purpose (`engineering_codegen` 8192) and the tenant/task token budgets of the budget ledger apply.
  GPU: not applicable - no GPU control exists; inference is whatever the local model server uses.

### Hardening round: explicit resource limits and abandoned inferences

* **Abandoned inferences are bounded** (`codegen.MAX_ABANDONED_INFERENCES` = 4 per process). A cancelled inference whose request
  thread has not ended within the 2 s grace join is counted; while 4 are still running a new inference fails closed with
  `CodegenError("inference_capacity_exceeded")` (termination `capacity_exceeded`, no provider call). With the real Ollama the
  closed client ends the request thread at once (verified live), so the counter stays 0.
* **Sandbox output** (`execution.run_bounded`): stdout/stderr are read in chunks into tail-only buffers (64 KiB per stream in
  memory); total output above 16 MiB kills the `docker run` client AND the named container (`docker kill` + `rm -f`) and marks
  the result `limit_exceeded="output"`, `truncated=True`, non-zero return code (fail closed). A result carries at most the last
  20000 chars; stored excerpts are redacted and capped by the profile `output_limit_chars`.
* **Docker logs**: `--log-driver=none` - the daemon keeps no copy of the container output (the CLI streams it through the attach
  channel, which still works; `--max-size` options would still store up to the limit on the host).
* **Files**: `/tmp` is a 64 MiB tmpfs; the root is read-only; `--ulimit fsize=128MiB` refuses any single larger file; the bind-mounted
  workspace is writable (the build needs `__pycache__`), so a host-side guard polls it every 0.5 s and kills the container once it
  has added more than 256 MiB or 20000 entries (`limit_exceeded="workspace"`). The guard is a polling bound, not a quota: a burst
  can exceed the limit by what is written between two polls. The workspace is a throwaway clone; the source repository is never mounted.
