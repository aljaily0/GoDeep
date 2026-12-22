# Kernel integration - Increment 3 (backend consumes the aurora kernel, ADR-0008)

## What was wired
- `aurora/aurora/principals.py`: immutable typed `Principal(kind user|agent|service, id, tenant_id)`; string principals still work
  (`str(p)` = `kind:id`; `is_agent_principal` / `normalize_principal` accept both). Kind is never inferred from the id.
  Tests: `aurora/tests/test_principals_typed.py`.
- `app/agent_kernel.py` (adapter; imports only aurora public modules):
  - Principals minted only from the authenticated identity (`mint_user_principal(TenantContext)`, `mint_service_principal(name)` from
    code/config). Request bodies carry no identity; models are `extra=forbid`.
  - Governed mode only: the sole `Orchestrator(...)` construction is `AgentKernel._orchestrator`, always with `governance=`, an
    `AgentRegistry(manifests=...)` and `ExecutionGuard(require_requester_policy=True, requester_policy=StaticRequesterPolicy({principal: {tenant}}))`.
    No API parameter or code path selects ungoverned execution (structural test scans `app/*.py`).
  - Kernel events go through an `EventSink` (collector) and are written, after the run, to the hash-chained audit
    (`agent.<event type>`) and the outbox (`aurora.agent.execution.started.v1` / `.completed.v1`, plus `.approved.v1`) in the SAME
    transaction as the `kernel_agent_executions` row and the idempotency record (test forces an outbox failure: nothing persists).
    Orchestrator-level refusals (non-ACTIVE, no manifest) emit no kernel event, so the adapter audits `agent.execution.refused`.
  - Per-tenant `ToolGateway` (deny-by-default tenant allow-list, kill switches); `kernel.set_tenant_tools(...)`.
  - Result approval: `POST .../agent-executions/{id}/approve-result {approval_id}` consumes an enterprise approval
    (`consume_approval`, exact binding: operation `agent.result.approve`, target `agent_execution/<id>`, artifact digest = result digest)
    and then a `TrustGate` with a deterministic `human_approval` verifier decides. Producers = the agent and the requester of the run,
    so the requester (or any agent principal) cannot approve; a denial rolls back the consumption (approval not burned) and is audited.
- `app/agent_executions_api.py`: `POST/GET/GET one /api/v1/organizations/{org}/agent-executions` (permissions `agents.manage` / `agents.read`,
  `Idempotency-Key`, RFC 9457, keyset cursor, task must be `approved`/`in_progress` and in the org). Runs INLINE; Temporal/durable
  execution is future work (a crash mid-run loses the run; retry with the same key).
- Migration `0025_kernel_agent_executions` (table + tenant RLS policy, guarded for `create_all` in 0001-0003).
- Outbox relay: `app/outbox_relay.py::run_relay_loop` (exponential backoff 1s..30s, idle sleep, interruptible graceful stop), started as a
  thread by `distributed_worker.py` and joined on shutdown.

## Problem codes (409 unless noted)
`agent_not_active`, `agent_not_registered`, `agent_version_mismatch` (runtime version has no manifest; fail closed, not bypassed),
`permissions_outside_manifest`, `agent_execution_refused`, `task_not_runnable`; 404 `agent_not_found`, `task_not_found`;
403 `trust_gate_denied`, `self_approval_forbidden`. A refused run is persisted (status `blocked`) and audited, then returned as problem+json.
After the aurora round-3 version alignment (agents 0.2.0 = catalog) the real catalog agents run governed
(`test_default_kernel_runs_real_catalog_agent_governed`); the version-mismatch precheck stays as a generic diagnostic.

## Guarantees
Tenant isolation (404 for outsiders, task/execution lookups scoped by org, RLS on the new table); no ungoverned path; agents cannot
approve; non-ACTIVE agents never execute; tool calls outside allow-lists are refused and audited; atomic audit+outbox+row.

## Remains / unverified
- Manifest registry, tool pins, allow-lists, kill switches are in-process memory (aurora `ports.py` stores have only InMemory
  implementations; no PostgreSQL store yet). Default kernel loads manifests only if the operator sets `AURORA_AGENT_CATALOG`
  (auto-registers/approves/activates with two service principals - an operator-level trust decision; a real approval workflow is future work).
- Manifests are platform-wide, not per tenant; only the tool allow-list is per tenant. Agents obtain the tenant gateway from the kernel.
- Inline execution; orchestrator discards `AgentResult.summary/metadata` (only `output_refs` persisted).
- Result-digest approval binds output refs/status, not artifact content. Relay delivery is at-least-once.
- Real Redis test needs `TEST_REDIS_URL` (see test report); worker thread wiring itself is not integration-tested.

## Verifier increment-2 findings addressed (tests: `tests/test_increment3_fixes.py`, `aurora/tests/test_principals_typed.py`)
| ID | Fix |
|---|---|
| I2A-9 | `principals.normalize_principal` now NFKD-normalises and drops Cf/Cc/Mn/Me plus blank letters (Hangul fillers U+115F/1160/3164/FFA0, Braille blank U+2800, U+17B4/5); helper API unchanged. Cross-script confusables (Cyrillic `а`) are NOT mapped: use `Principal` (strict id charset) for identities that matter. |
| I2B-1 | `enforce_rls_role` runs at app startup: warns loudly, and raises in production, when the DB role is a superuser or has BYPASSRLS. **Deployment requirement (compose files not edited by this agent):** run migrations as an owner role and the app as `NOSUPERUSER NOBYPASSRLS` (see ENTERPRISE_CORE_INCREMENT_2.md for the role SQL). `docker-compose.yml` and `docker-compose.app-ha.yml` currently use the superuser `aurora` for both, so RLS, REVOKE and trigger hardening are inert there until split. |
| I2B-2 | v1 `/tasks/{id}/start|complete` restore the legacy rule: an operator cannot advance a task assigned to another member (403 `task_assigned_to_other`). Not restored: the legacy `AuditLog` row (v1 writes the hash chain instead). |
| I2B-3 | Migration `0026_backfill_approval_expiry` backfills `created_at + 24h`; additionally NULL `expires_at` is treated as expired (use and decision). |
| I2B-4 / B8 | Allowed reads (GET/HEAD/OPTIONS) are no longer chained and take no org lock; denials and all non-read requests still are. |
| I2B-5 | Relay: one PostgreSQL session advisory lock (dedicated connection) so a single relay publishes at a time => ordered; a second relay returns 0. No row locks/transaction during Redis I/O; the published prefix is marked even if a later `xadd` fails. Outbox `created_at` is now strictly monotonic per process (clock-tick ties used to let the random uuid reorder events). Trade-off: no parallel relays. |
| B6 | `decode_cursor` accepts only JSON integers 0..2^31-1 (Infinity/NaN/true/floats/strings -> 400). Approvals list is still OFFSET paged. |
| B3 | Documented: the ORM guard covers entity DML only; `delete(Table)`, `text()` and connection-level DML bypass it. The protection that holds is the PostgreSQL trigger (UPDATE/DELETE/TRUNCATE) plus `REVOKE` from the app role, which requires the role split above. |
| I2A-5 | The adapter builds only governed orchestrators (see above); the ungoverned path (which ignores an attached registry) is unreachable from the API. |
