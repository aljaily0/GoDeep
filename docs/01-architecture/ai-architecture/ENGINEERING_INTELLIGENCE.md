# Engineering Intelligence (AURORA Phase 3) - backend

Flow: natural-language request -> AI interpretation (AI Gateway) -> authorized READ-ONLY repository inspection (evidence
refs) -> AI plan (AI Gateway) -> deterministic validation -> independent plan verification -> human approval bound to plan
VERSION + DIGEST -> governed execution REQUEST (persisted, never executed; Phase 5 consumes it).

Code: `app/engineering_repos.py` (registry/authorization), `app/engineering_service.py` (activities, intake, engine),
`app/engineering_api.py` (REST), `app/engineering_worker.py` (recovery loop), migration `0045_engineering_intelligence`.
Pure logic (inspection, agent, validation, verifier, workflow definition) lives in `aurora/aurora/engineering/`.

## API (prefix `/api/v1/organizations/{organization_id}/engineering`)
Errors are RFC 9457 problems with a stable `code`. Foreign tenant rows are 404. No response contains an absolute path.

| method / path | permission | notes / problem codes |
|---|---|---|
| POST /repositories | security.manage | `{name, root_key, relative_path, classification}` -> 201. 403 `repository_not_allowlisted`/`repository_root_not_configured`, 422 `repository_unavailable` (bad path, symlink, outside root), 409 `repository_name_exists`. Audit `engineering.repository.registered` |
| GET /repositories, /repositories/{id} | software.read | list / one + current revision (`commit`, `ref`, `content_hash`, `source`) and `available` |
| POST /repositories/{id}/disable | security.manage | audit `engineering.repository.disabled` |
| POST /requests | tasks.create AND software.read | `Idempotency-Key` REQUIRED (428). `{repository_id, title 2..240, request 10..8000}` -> 202 `{task_id, execution_id, journey}`. 503 `engineering_agent_disabled`, 429 `rate_limited` (5/min/user, in-process), 404/403/409/422 repository codes |
| GET /tasks/{id} | tasks.read | journey: task, run (status, stage, error_code), repository+revision, interpretation, latest plan (+validation, verification, findings/claims), approval, execution_request, events |
| GET /tasks/{id}/plans, /plans/{version} | tasks.read | versions / full plan doc + steps + validation + verification + approval |
| GET /tasks/{id}/context | software.read | evidence refs, tool invocations (allowed/denied + code), digests; excerpts only for repo classification public/internal or caller with security.read |
| POST /tasks/{id}/plans/{v}/validate | tasks.read | re-runs deterministic validation, no state change |
| POST /tasks/{id}/plans/{v}/approve | tasks.approve | `{plan_digest, reason}`. 409 `task_not_awaiting_approval`, `plan_version_stale`, `plan_digest_mismatch`, `plan_not_approvable`, `plan_not_verified`, `plan_integrity_error`; 403 `self_review_forbidden`. Creates a granted `EnterpriseApproval` (`engineering.plan.execute`, target `task_plan` `<task>:v<version>`, digest = plan digest, TTL `AURORA_ENGINEERING_APPROVAL_TTL_SECONDS`); task -> APPROVED |
| POST /tasks/{id}/plans/{v}/reject | tasks.approve | reason required; plan `rejected`, task REJECTED |
| POST /tasks/{id}/plans/{v}/request-changes | tasks.approve | `{feedback 1..4000}` -> 202. Revokes granted approvals (`approval.revoked`), plan `changes_requested`, task -> PLANNING, NEW run (revision_attempt+1, feedback) -> new plan version needing a new approval. 409 `execution_already_requested` once a request exists |
| POST /tasks/{id}/execution-requests | tasks.update | `Idempotency-Key` REQUIRED; `{plan_version, plan_digest}` -> 201. Checks: task APPROVED, latest approved plan, kill switch inactive (503 `kill_switch_active`), repository still authorized and revision unchanged (409 `repository_revision_changed`), approval usable (409 `approval_expired`/`approval_already_consumed`/...), `verify_execution_request` (409 `execution_request_verification_failed`, VerificationRecord always written), then single-use `consume_approval`. Stores artifact `engineering.execution_request` (`status: pending_execution_phase`). NEVER executes; task stays APPROVED |
| GET /tasks/{id}/execution-request | tasks.read | stored request or 404 `execution_request_not_found` |
| POST /tasks/{id}/reanalyze | tasks.manage | only FAILED tasks (`reopen` + new run) |
Existing routes reused: `GET /tasks/{id}/events`, `/tasks/{id}/verifications`, `/tasks/{id}/artifacts`, `/approvals`.
The generic `/approvals/{id}/consume` refuses `engineering.*` (`operation_reserved`).

## Persistence map (no competing entities)
- `engineering_repositories` (new, RLS): root KEY + RELATIVE path only.
- `kernel_agent_executions`: one row per run (agent `engineering-intelligence@1.0.0`, `trace_id`, status running/succeeded/failed/blocked, `error` = stable code).
- `execution_artifacts` (UNIQUE(execution_id, kind) = retry idempotency): `engineering.request`, `.interpretation`, `.context` (snapshot + sanitized excerpts), `.plan.v<N>`, `.validation.v<N>`, `.execution_request`.
- `task_plans` / `task_steps` via `save_plan` (`details` columns hold the full plan document / extra step fields; digest = `plan_digest`).
- `verification_records`: kinds `engineering_plan`, `engineering_execution_request` (verifier `aurora.engineering.plan_verifier/1`).
- `enterprise_approvals`, `task_events` (operations `created, analysis_started, context_collected, plan_proposed, plan_validated, plan_verified, plan_ready, plan_approved, plan_changes_requested, execution_requested, analysis_failed`), chained audit, outbox.
- Workflow: `workflow_history_events` / `workflow_activity_results` (instance `eng:<task>:<execution>`).

## Workflow and recovery
`engineering_analysis/1`: mark_analyzing -> interpret -> collect_context -> plan (one re-plan with validator feedback) ->
persist_plan -> verify_plan -> await_approval; any failure -> `eng.fail`. Activities are idempotent (artifact kind unique per
execution, event-once checks, task-state checks before transitions). The API schedules a best-effort immediate advance; the
worker (`python -m app.engineering_worker`) advances every `running` run, starts runs whose workflow never started, and
resumes dead workers from the hash-chained history (lease expiry 300 s). Failure = task FAILED with code (`model_output_invalid`,
`plan_validation_failed`, `plan_verification_failed`, gateway code such as `ai_not_authorized`/`kill_switch_active`, ...);
there is never a static or fallback plan. After a halt/failure use `POST .../reanalyze`.

## Security controls
- Repository roots only from server config; per-root organization allow-list; full chain re-run at every use (row active, tenant, root configured, org allowlisted, provider path rules: no absolute/`..`/backslash/NUL, no symlink/junction on any component, inside root, protected + excluded paths never listed or read, files opened `rb` only).
- No write/patch/shell/build/test/git/network code path exists in Phase 3. Original repository unchanged (tested: tree digest + mtimes).
- Every model call: AI Gateway, agent principal `agent:engineering-intelligence@1.0.0`, purpose `engineering_analysis` (task-scoped, EXTERNAL; tenant policy must allow it, default deny), trace id and task id in usage records. Request text is secret-redacted before storage; excerpts are sanitized (secret lines, PII, prompt-injection withholding) before the model sees them; model output is redacted before storage.
- Approval bound to plan version + digest; reserved prefix `engineering.`; revoked on revision; consumed once at execution request; approver must pass `can_review` (no self-approval unless sole owner); the verifier re-reads cited evidence and re-validates independently.
- Emergency stop: workflow engine kill switch (kernel tables, fail closed), the gateway's own check, and the execution-request refusal.
- Content of confidential/restricted repositories (findings, excerpts) is withheld from callers lacking `security.read` (plans: also visible to `tasks.approve`).

## Configuration
`AURORA_REPO_ROOTS` (JSON `{"<key>": {"path": "<absolute dir>", "organizations": [<org ids>]}}`; invalid -> no roots, production refuses to start),
`AURORA_ENGINEERING_AGENT` (`0` default / `1`), `AURORA_ENGINEERING_APPROVAL_TTL_SECONDS` (86400; 300..604800),
`AURORA_WORKFLOW_HISTORY_KEY` (HMAC of the workflow history; >= 32 chars required in production when the agent is enabled),
`ENGINEERING_WORKER_INTERVAL_SECONDS` (worker loop, 5).

## Operations
1. Mount the repositories on the server; set `AURORA_REPO_ROOTS`, `AURORA_ENGINEERING_AGENT=1`, history key; restart API + worker (the manifest is registered/approved/activated by two service principals at kernel start).
2. Configure an AI provider (Phase 2: `AURORA_AI_PROVIDERS`, models, Vault key) and, per tenant, `PUT /ai-policy` with `external_enabled`, an allowed provider, `allowed_purposes` including `engineering_analysis`, and `max_external_classification` >= the repository classification (RESTRICTED never leaves).
3. An owner registers repositories (`POST /repositories`); members with `tasks.create` submit requests.
4. Run the worker: `python -m app.engineering_worker` (or `--once`). Emergency stop: `PUT /agent-kill-switch`.
Real-model acceptance needs an authorized credential; automated tests use a mocked provider only.

## Limitations
Local directories only (provider port allows GitHub/GitLab later). The revision of a non-git directory is a content hash (bounded; unknown when the tree exceeds inspection limits). The in-process rate limit is per API process. A halted workflow is terminal: re-run through `reanalyze`. Plan JSON in `task_plans.details` is a denormalised copy; the immutable artifact is authoritative (the digest is re-checked on approval).

## Rollback
`alembic downgrade 0044_ai_gateway` (archives a non-empty `engineering_repositories` into `__0045_archive_engineering_repositories`, drops the two `details` columns; artifacts, events, approvals are untouched); revert the code; unset `AURORA_ENGINEERING_AGENT` (requests are then refused 503, gateway denies the agent).

## Independent quality gate follow-up
An independent reviewer (who did not write the code) found no Critical/High issue; Medium findings were fixed:
- **M1 generic task routes bypassed the plan approval** (`POST /tasks/{id}/approve` / `start` moved an engineering task to
  APPROVED / EXECUTING without a digest-bound approval). Fixed centrally in `task_lifecycle._apply`: a task carrying an
  `engineering.request` artifact can enter ANALYZING..COMPLETED only through the engineering operations
  (`ENGINEERING_OPERATIONS`); everything else gets 409 `engineering_task_governed`. Reject/cancel/expire/fail stay available.
  Phase 5 must add its own operations there and key execution off the persisted execution request, not off task state.
- **M2 any `tasks.create` member could plant a pending `engineering.*` approval** that the lookup then preferred. The generic
  `/approvals` request / grant / reject routes now refuse the `engineering.` prefix (403 `operation_reserved`) and the
  engineering lookup only considers rows it writes (`granted` / `revoked`).
- **M3 sanitizer gaps**: whole PEM blocks, short credential assignments (`DB_PASSWORD = 'hunter2hunter2'`, env-style
  `API_KEY=...`) and Arabic prompt-injection phrases are now handled (`inspection.sanitize_text`); ordinary code that merely
  mentions passwords/tokens is kept (tested both ways).
- **M4 Windows 8.3 short names** (`ENV~1` -> `.env`) bypassed the protected-path list: `~<digit>` segments are refused and the
  canonical (long) name of an existing path is re-checked against the same rules. **L1 hard links** are refused
  (`hardlink_refused`) and excluded from the content hash.
Open (documented, Low): a root allow-listed for several organizations lets each of them register any directory under it -
configure one root per tenant (or a per-tenant sub-directory as its own root); `GET /repositories/{id}` computes the content
hash on every call (bounded by the inspection limits, not rate limited); the verifier reuses `validate_plan` (independent
call and inputs, same rules); a crash between a model call and its artifact write repeats that model call (cost, never a
duplicate record); the symlink tests could not run on this Windows host (junction/reparse-point refusal did run).
