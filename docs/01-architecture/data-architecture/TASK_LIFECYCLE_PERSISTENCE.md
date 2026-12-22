# Task lifecycle persistence (AURORA Phase 1 foundation, migration 0042)

Scope of this document: the persistence layer and the transition service. API routes, agent-result propagation and the
AI containment are separate Phase 1 work items and are described elsewhere.

## Journey state model

`tasks.status` keeps exactly its five legacy values. A new column `tasks.journey_state` (String(30), NOT NULL, default
`CREATED`) holds the precise lifecycle state; `status` is **derived** from it and the database enforces the pairing
(`ck_tasks_journey_status`, present on PostgreSQL and in the SQLite model):

| journey_state | status |
|---|---|
| CREATED, ANALYZING, PLANNING, AWAITING_APPROVAL | pending |
| APPROVED | approved |
| EXECUTING, VERIFYING | in_progress |
| COMPLETED | completed |
| REJECTED, FAILED, CANCELLED, EXPIRED | rejected (coarse "closed without completion") |

### Transitions (single table: `TRANSITIONS` in `app/task_lifecycle.py`)

```
CREATED            -> ANALYZING, PLANNING, AWAITING_APPROVAL, APPROVED, REJECTED, CANCELLED, EXPIRED
ANALYZING          -> PLANNING, AWAITING_APPROVAL, REJECTED, FAILED, CANCELLED
PLANNING           -> AWAITING_APPROVAL, REJECTED, FAILED, CANCELLED
AWAITING_APPROVAL  -> APPROVED, REJECTED, CANCELLED, EXPIRED
APPROVED           -> EXECUTING, AWAITING_APPROVAL (content changed: re-review), CANCELLED, EXPIRED
EXECUTING          -> VERIFYING, COMPLETED, FAILED, CANCELLED
VERIFYING          -> COMPLETED, FAILED, EXECUTING (remediation)
COMPLETED          -> (none)
REJECTED / FAILED / CANCELLED / EXPIRED -> CREATED   only through reopen()
```

* `transition(db, task, to_state, actor_user_id=..., actor_kind='user'|'system'|'agent', operation=..., reason=...)` is the
  only code that changes either column. The caller passes a row-locked task (`load_task_for_update`). It validates
  (409 `invalid_task_transition`, or 409 `task_reopen_required` when a closed task is sent to CREATED), applies the change
  as a compare-and-set `UPDATE ... WHERE journey_state = <from>` (409 `task_state_conflict` on a concurrent change), and in
  the **caller's transaction** appends the `task_events` row (next `seq` per task), a hash-chained audit event
  (`task.<operation>`, overridable via `audit_action`) and an outbox event `aurora.task.<operation>.v1`. It never commits;
  any exception leaves no partial event once the caller rolls back.
* `reopen(db, task, actor_user_id=..., reason=...)` is the explicit governed operation (the caller checks `tasks.manage`):
  REJECTED/FAILED/CANCELLED/EXPIRED -> CREATED, reason mandatory (422 `reason_required`). An ordinary edit never reopens.
* `record_created(db, task, ...)` writes event seq 1. The v1 create route audits/publishes `task.created` itself; legacy
  creation paths pass `announce=True`, so record_created also writes the chained audit event `task.created` and the outbox
  event `aurora.task.created.v1` (exactly once per task, same transaction).
* `can_review(db, ctx, task)` is the shared self-review rule: the creator may not approve/reject their own task unless
  they are the sole owner of a one-member organization.
* **Guard**: a `before_flush` listener on `sqlalchemy.orm.Session` (registered in `app/db.py`) raises
  `RuntimeError("task state changed outside task_lifecycle")` when code assigns `task.status` / `task.journey_state`
  directly, or adds a Task whose state is not pending/CREATED. `task_lifecycle.GUARD_ENFORCED` is the switch (leave True).
  Limits: bulk `UPDATE tasks` statements are not seen by the guard (the CHECK still prevents an inconsistent pair).

## Tables (all created only if missing; migrations 0001-0003 `create_all` on fresh databases)

| table | tenant key | notes |
|---|---|---|
| task_events | organization_id, composite FK (organization_id, task_id) -> tasks(company_id, id) | UNIQUE(task_id, seq); append-only |
| task_plans | same | UNIQUE(task_id, version); UNIQUE(organization_id, id) |
| task_steps | same + FK (organization_id, plan_id) -> task_plans | UNIQUE(plan_id, position) |
| execution_artifacts | same + FK (organization_id, execution_id) -> kernel_agent_executions | UNIQUE(execution_id, kind); classification column; append-only |
| verification_records | same + FKs to task, execution, artifact | verdict CHECK pass/fail/error; append-only |
| kernel_consumed_decisions | none (platform-wide) | aurora DecisionLedgerStore; like kernel_manifests the port carries no tenant and ids are unguessable digests, so no RLS |
| workflow_history_events | tenant_id text, PK (tenant_id, instance_id, seq) | aurora WorkflowHistoryStore; append-only, hash chain verified by the engine |
| workflow_activity_results | tenant_id text, PK (tenant_id, key) | insert-only, first write wins |

Also added: `uq_tasks_company_id_id` on tasks and `uq_kernel_exec_org_id` on kernel_agent_executions (targets of the
composite FKs; both are supersets of the primary key, so no existing row can violate them). Composite FKs are
`ON DELETE RESTRICT`: a task that has history cannot be deleted (the legacy DELETE endpoint must refuse such tasks).

### Row-Level Security (PostgreSQL)

Every tenant table has `ENABLE` + `FORCE ROW LEVEL SECURITY` and the strict 0041 policy:
`app.rls_system = 'on' OR <tenant column> = NULLIF(current_setting('app.current_org_id', true), '')[::integer]` for USING and
WITH CHECK (integer `organization_id`; text `tenant_id` for the two workflow tables). With no organization scope a session
sees and writes nothing. The tables are in `enterprise_core.RLS_PROTECTED_TABLES`, so the startup check refuses to run
with a missing policy or a role that bypasses RLS.

### Append-only

A row trigger (`task_records_append_only()`) rejects UPDATE and DELETE on task_events, execution_artifacts,
verification_records, workflow_history_events and workflow_activity_results for **every** role. There is deliberately
no TRUNCATE trigger: the shared test cleanup truncates all tables; TRUNCATE needs ownership/privilege the application
role does not have. `db/provision_app_role.sql` additionally revokes UPDATE/DELETE/TRUNCATE on these tables from the
application role only if it is extended (not part of this change) - the trigger is the guarantee.

### Retention and classification

`COMMENT ON TABLE` carries the classification and retention note of each table. Events, artifacts, verifications and
workflow history are kept for the life of the task/workflow; there is no automatic purge (a purge would be a governed owner
operation that disables the trigger deliberately). `execution_artifacts.classification` is one of
public/internal/confidential/restricted; readers must require a stronger permission for confidential/restricted content. The read API is deny-by-default: only
`public`/`internal` content is open to `tasks.read`/`agents.read`; any other value (including an unknown or misspelt one)
needs `agents.manage`.

## Migration 0042 and rollback

* Upgrade backfills `journey_state` from `status` (pending->CREATED, approved->APPROVED, rejected->REJECTED,
  in_progress->EXECUTING, completed->COMPLETED). An unknown legacy status aborts the migration ("refusing to guess").
* **Downgrade never silently deletes history.** Each non-empty new table is copied to `<table>__0042_archive` (a numeric
  suffix is added if that name exists), empty tables are dropped, `tasks.journey_state` is copied to
  `tasks_journey__0042_archive(company_id, task_id, journey_state)` before the column and the two unique constraints are
  dropped. Archive tables have RLS enabled with no policy (unreadable for the application role). Nothing removes them
  automatically; drop them deliberately once no longer needed. Re-upgrade re-derives journey_state from `status` (restore
  the precise states from the archive manually if required).
* Rollback of a deployment: run the previous application version only after `alembic downgrade 0041_strict_rls`; older code
  writes `tasks.status` directly, which is why the column cannot stay half-migrated.

## Not wired yet

* `task_plans`, `task_steps`, `verification_records`, `execution_artifacts` have no producer yet (plans/verification come
  in later phases; artifacts are written by the agent-result propagation work item). `save_plan`/`latest_plan` exist and are tested.
* `PgDecisionLedgerStore` and `PgWorkflowHistoryStore(tenant_id)` (in `app/kernel_stores.py`) are tested adapters, but no
  running engine is configured with them yet; the in-memory defaults are still used at runtime.
* Existing code that assigns `task.status` directly must be rerouted through `task_lifecycle` (the guard now raises).

## API consolidation, legacy governance, containment and audit_logs isolation (Phase 1, second part)

### Canonical v1 API (`app/tasks_api.py`, `/api/v1/organizations/{org}/tasks`)
`task_v1_json` gains `journey_state` (additive). Create calls `record_created`; start (`APPROVED->EXECUTING`) and complete
(`EXECUTING|VERIFYING->COMPLETED`) go through `transition()` keeping response shapes, outbox names and the operator
assignment rule (audit actions stay `task.in_progress` / `task.completed`; the outbox PAYLOAD is now the service payload
instead of the task JSON). New operations, all optionally idempotent via `Idempotency-Key` (replay returns the stored
200 with `Idempotent-Replay: true`; same key + other payload 422; a duplicate WITHOUT key is rejected by the state machine):

| method / path | permission | rules / codes |
|---|---|---|
| POST /{id}/approve `{reason?}` | tasks.approve | `can_review` (403 `self_review_forbidden`); 409 `invalid_task_transition`; outbox `aurora.task.approved.v1` |
| POST /{id}/reject `{reason}` | tasks.approve | reason required (422 `reason_required`); self-review rule; `...rejected.v1` |
| POST /{id}/cancel `{reason}` | tasks.manage | reason required; `...cancelled.v1` |
| POST /{id}/reopen `{reason}` | tasks.manage | only REJECTED/FAILED/CANCELLED/EXPIRED -> CREATED; reason required; `...reopened.v1` |
| GET /{id}/events | tasks.read | ordered `task_events` of the task |
Cross-tenant ids answer 404 (`organization_not_found` / `task_not_found`).

### Legacy `/api/companies/{id}/tasks...` treatment (`app/api.py`)
Every direct `Task.status` write and every `Task(...)` construction now goes through `task_lifecycle` (events + chained audit +
outbox); the existing `audit_logs` rows (read by execution-history / lifecycle-summary) are still written.

| endpoint | treatment |
|---|---|
| POST /tasks, follow-up automation task, planning/generate, ai-ceo/plans/approve, agents/run | `record_created(announce=True)`: event seq 1 + chained audit `task.created` + outbox `aurora.task.created.v1` |
| PATCH /tasks/{id} | content change on APPROVED -> `AWAITING_APPROVAL` (event `content_changed`); content change on REJECTED/FAILED/CANCELLED/EXPIRED -> 409 `task_reopen_required`; status is not patchable |
| DELETE /tasks/{id} | refused 409 `task_has_history` for every role (tasks own an append-only journey; no frontend caller). Use v1 `cancel` |
| POST /tasks/{id}/approve, /reject | `can_review` + `transition` (legacy 403/409 bodies kept) |
| POST /tasks/{id}/start, /complete, /status, /complete-after-review | `transition` (`started` / `completed` / `completed_after_review`); `/status` to the current state stays the legacy audited no-op |
| POST /tasks/start-bulk, run-internal-actions, run-internal-reports | `transition` to EXECUTING (`started`, details.source) |
| POST /tasks/execute-bulk | external AI only through the AI Gateway (Phase 2); Phase 1 containment below is superseded |
| GET /workflow/overview | `transitions` derived from `TRANSITIONS` (adds `journey_transitions`, `governed_operations`) |

### External AI containment in api.py
> SUPERSEDED in Phase 2: `app/ai_containment.py` was removed; every model call goes through the AI Gateway (default posture: denied). See `docs/01-architecture/ai-architecture/AI_GATEWAY_INTEGRATION.md`. The text below describes the Phase 1 state.

`make_plan` (used by planning/generate, ai-ceo plans preview, agents/run) consults `external_ai_permitted("planning")` before
importing `openai`; it returns the deterministic plan with source `local_fallback` (never `openai`). `execute-bulk` checks
`external_ai_permitted("task_output")` first and answers problem 503 `external_ai_disabled` before any lookup, transition or
comment write; the former provider code below the gate is unreachable until the Phase 2 AI Gateway.

### audit_logs isolation (migration 0043_audit_logs_rls)
FORCE RLS + strict `tenant_isolation` (`company_id = app.current_org_id` or system flag) on `audit_logs`, added to
`RLS_PROTECTED_TABLES`. Writers/readers verified: all request handlers run under a tenant context; `api.audit()` now scopes
its own insert to its company (flushing pending rows first) for the `require_company()` handlers and bootstrap/create_company;
`audit_user_security_event` writes one row per membership under that company's scope, then clears it; the `/audit` reader
sets the org scope; `software_worker` / `software_test_service` use sanctioned system scopes. Downgrade drops the policy and
disables RLS (no data touched).

### Findings that needed no code change
* `distributed_jobs` / `distributed_outbox` (migration 0020): no tenant column, no HTTP route touches them. The only
  writer is `app/distributed_runtime.py:115 enqueue_job`, which has NO caller in `app/` (grep: only the docs mention it);
  the only consumer is `distributed_worker.py:49-53 handle()`, whose allow-list is `ops.noop`. Not reachable by a tenant
  user; if a business handler is added later the tables need a tenant key + RLS first.
* `departments`, `agents`, `automation_rules`, `notifications`, `knowledge_documents` are not RLS-protected, but every
  reader/writer in `app/` filters by `company_id` (and `user_id` for notifications) after `require_company`; a grep of
  `query(Agent|Notification|AutomationRule|Department)` / `db.get(...)` finds no unscoped access. No cross-tenant path
  found; database-level RLS for them stays a Phase 9 hardening item.
