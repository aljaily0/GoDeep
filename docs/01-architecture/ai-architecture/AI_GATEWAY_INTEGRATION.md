# AI Gateway integration (AURORA Phase 2, backend)

`aurora.ai_gateway.AIGateway` (see `aurora/docs/AI_GATEWAY.md`) is the only path from the backend to a model.
`backend/app/ai_gateway_service.py` wires its ports onto the existing backend infrastructure; nothing is re-implemented
(chained audit, kill switches, RLS helpers, Vault client, PII redactor, classification, prompt registry are reused).

## Default posture (nothing configured)

* No provider is registered. `OPENAI_API_KEY` alone enables nothing; `OPENAI_MODEL` is legacy and ignored.
* Every external request is denied with `no_authorized_provider` (and evidenced). Callers fall back safely:
  `make_plan` -> local plan (`source: "local_fallback"`, `fallback_reason`), `execute-bulk` -> `503 external_ai_disabled`,
  codegen -> deterministic scaffold (`deterministic_scaffold_ai_not_authorized`).
* A tenant gets external AI only when (1) the deployment registers a provider, (2) the tenant has an AI policy with
  `external_enabled`, the provider and the purpose listed and a classification ceiling, (3) the secret is available,
  (4) the emergency stop is off and (5) budgets allow it.

## Settings (`app/config.py`)

| Setting (env) | Meaning |
|---|---|
| `AURORA_AI_PROVIDERS` | comma list of provider ids to register (`openai`). Empty = none. Unknown id = invalid config. |
| `AURORA_OPENAI_MODELS` | JSON list, required with `openai`: `[{"model_id","model_version","context_window","max_output_tokens","capabilities":["text","structured_output","tool_calling","streaming"],"quality_tier":"standard\|high","pricing":{"currency","input_per_mtok","output_per_mtok","cached_input_per_mtok"},"data_handling":{"retention","training_use","region"}}]`. Prices/limits are configuration, never invented. `training_use` yes/enabled/true/opt_out_required excludes the model. |
| `AURORA_OPENAI_BASE_URL`, `AURORA_OPENAI_ORGANIZATION` | optional endpoint / organization for the adapter |
| `AURORA_VAULT_URL`, `AURORA_VAULT_TOKEN` (or `VAULT_TOKEN`), `AURORA_VAULT_MOUNT`, `AURORA_VAULT_NAMESPACE` | Vault KV v2 secret store; key path `ai/providers/openai/api_key` (field `value`), read as principal `service:ai-gateway` |
| `AURORA_AI_ENV_SECRETS` | DEV ONLY: serve `OPENAI_API_KEY` as that secret. `validate_production_settings` REJECTS it; production also requires `AURORA_VAULT_URL` when a provider is enabled. |

Invalid configuration fails startup in `validate_production_settings` (all environments) and, at runtime, yields a gateway
with no providers (fail closed).

## Purposes

`planning`, `task_output`, `software_codegen` (active call sites), `software_repair` (registered, NOT active: no caller;
usable only if a tenant policy explicitly lists it), plus the gateway defaults (`summarization`, `classification`, `chat`).

## Database (migration `0044_ai_gateway`, down_revision `0043_audit_logs_rls`)

* `ai_tenant_policies(organization_id pk fk, policy_json, version, updated_by, updated_at)` - strict FORCE RLS.
* `ai_usage_records(request_id pk, organization_id, task_id null, execution_id, agent_id, principal, purpose, provider, model, location, classification_declared/effective, decision, outcome, error_category, input/output/total/cached_tokens, usage_source, cost_estimated, cost_reported, currency, latency_ms, attempts, trace_id, created_at)` - FORCE RLS, composite tenant-aware FK `(organization_id, task_id) -> tasks(company_id, id)`, APPEND-ONLY trigger. Metadata only: never prompt/response text. `decision` allowed|denied, `outcome` success|denied|failed, `error_category` = gateway code.
* `ai_budget_counters(organization_id, scope tenant|task, scope_key, period, reserved_*, used_*)` pk on those four - FORCE RLS; tenant rows `('tenant','',YYYY-MM)`, task rows `('task','task:<id>','')`.
* `ai_prompt_versions(name, version, ...)` - PLATFORM-WIDE (no tenant column, no RLS), like `kernel_manifests`: prompts are platform assets bound to agents/purposes, not tenant data, and aurora's `PromptStore` port carries no tenant. Trigger: drafts editable; an approved row may only change `status` to `retired`; retired rows are frozen; only drafts can be deleted.
* The three tenant tables are in `RLS_PROTECTED_TABLES` (startup RLS check).
* Downgrade archives every non-empty table to `<name>__0044_archive` (unreadable to the app role) before dropping; empty tables are dropped.

## Ports (all in `ai_gateway_service.py`)

* `PgPolicyStore` - tenant-scoped read each time (no cache; a change is seen by every worker). Corrupt row => gateway denies `policy_evaluation_failed`.
* `PgBudgetLedger` - `reserve`/`settle`/`release` are each ONE short transaction under `SELECT ... FOR UPDATE` on the counter rows (tenant row, then task row: fixed order), committed immediately, so concurrent requests on any worker see reservations: no overspend. Limitation: no per-reservation row, so a worker that crashes between reserve and settle leaves its reservation counted (conservative) until an operator reconciles `reserved_*`.
* `PgEvidenceSink` - stages the gateway's usage record and writes it with the chained audit event (`ai.request.allowed|denied|failed`) in ONE transaction of its own session, so evidence persists even if the caller's transaction rolls back. A failure fails the request (`evidence_unavailable`). A request whose tenant does not exist cannot be attributed to any chain: it is logged (code/purpose only) and dropped (it can never have been dispatched).
* `DbTaskResolver` - task must exist in that organization (`task_not_in_tenant` otherwise; the evidence row then stores `task_id NULL`).
* Kill switch - `PgKillSwitchStore` (`kernel_kill_switches`, the rows the admin API writes) when the kernel is persistent, else the kernel's in-process switch. Read failure => `kill_switch_unavailable` (deny).
* `PgPromptStore` - persistence for `PromptRegistry`. The default gateway has NO prompt registry (any `prompt_name` => `prompt_not_approved`); wiring an approval workflow is out of scope.
* Metrics (`app/metrics.py`): `aurora_ai_requests_total{provider,model,purpose,outcome,classification}`, `aurora_ai_request_duration_seconds{provider,purpose}`, `aurora_ai_tokens_total{direction}`, `aurora_ai_denials_total{code}`. Emission is wrapped: a metric failure never changes an outcome; telemetry is not the audit.

## API (`app/ai_api.py`, `/api/v1/organizations/{org}`)

| Route | Permission | Notes |
|---|---|---|
| `GET /ai-policy` | `security.read` | policy (default deny), `version`, available providers/purposes |
| `PUT /ai-policy` | `security.manage` | body `expected_version` (0 when none; 409 on mismatch), `external_enabled`, `max_external_classification` PUBLIC\|INTERNAL\|CONFIDENTIAL (RESTRICTED -> 422), `allowed_providers` (registered ids only), `allowed_purposes` (registered purposes), `redact_pii_external`, `block_on_injection`, `budgets{tenant_monthly_tokens,tenant_monthly_cost,task_tokens,task_cost}` (>= 0 or null). Chained audit `ai.policy.updated` with field-level diff. |
| `GET /ai-usage?limit&period=YYYY-MM` | `security.read` | totals by period/provider/model/purpose, recent records, budget counters; `content_included: false` |
| `GET /ai-providers` | `security.read` | registered models, capabilities, pricing, data handling, health (configuration check, no tenant data); never secrets |

Non-members get 404 (RLS + tenant dependency). `task_output` is task-scoped: it must carry a same-tenant task (else `task_required`), so task budgets cannot be bypassed; non-task purposes (planning, codegen) are bounded by tenant budgets only. `cached_tokens` is recorded from provider usage when reported.

## Call-site behaviour

| Call site | Allowed | Denied / failed |
|---|---|---|
| `make_plan` (`ai-ceo/plans/preview`, `planning/generate`, legacy agent run) | `source` = provider id, plan validated, `ai_request_id`; goal is an UNTRUSTED message, declared INTERNAL | local plan, `source: "local_fallback"`, `fallback_reason` = gateway code (or `plan_invalid`), response shape unchanged otherwise |
| `tasks/execute-bulk` | per task `task_output` with `task_id` (resolver + task budget), task text untrusted; comment gets a provenance footer; chained `task.ai_output_generated` carries provenance (request id, provider, model, prompt, usage, classification); legacy audit has the same ids | no provider registered: `503 external_ai_disabled`; otherwise before ANY write: policy `403 ai_not_authorized`, stop `503 kill_switch_active`, budget `429 budget_exceeded`, injection `422 prompt_injection_detected`; provider/format failures are per-task `ok:false` + `code` as before. The body always has `gateway_code` and `request_id`. |
| `software_codegen.generate_source[_ex]` | `model_generated_static_syntax_validated`; provenance in `worker_result.json` (`ai_provenance`); principal `service:software-worker` | `deterministic_scaffold_ai_not_authorized` / `_provider_error` / `_model_output_invalid` / `_gateway_unavailable` / `_no_tenant_context` |
| `software_repair_provider.create_openai_repair_provider(gateway=, tenant_id=)` | NOT active. Returns `None` unless a gateway AND tenant are passed; the callback uses purpose `software_repair`, denied unless the tenant policy lists it. No caller is activated. | `None` |

The gateway commits its own evidence transactions; call sites therefore run the model call BEFORE the request's own writes
(execute-bulk is two-phase: model calls, then comments/transitions/audit in one commit), otherwise the sink would wait on
the request's chain lock.

## Rollback

`alembic downgrade 0043_audit_logs_rls` (data archived, see above); remove `AURORA_AI_PROVIDERS` to disable all external AI
immediately without a deploy (the gateway then has no providers). The emergency stop (`PUT .../agent-kill-switch`) blocks
every model call within one request.

## Independent verification follow-up (Phase 2)

Fixed after the independent review:
* **M3** — a provider failure that may have been processed and billed (timeout, unavailable, unknown, malformed
  response, content filter, cancelled) now charges the reservation estimate instead of releasing it; only failures that
  certainly never reached the model (not configured, auth, bad request, rate limited) release it.
* **M4** — the OpenAI adapter requests `strict: true` only for schemas that strict mode accepts (all properties
  required, `additionalProperties: false`, supported keywords only); otherwise `strict: false`. The gateway validates
  every structured response itself in both cases.
* **M5** — `AURORA_OPENAI_BASE_URL` must use https; plain http is accepted only for a loopback host.

Known limitations (documented, not fixed in Phase 2):
* **M1** — evidence (`ai_usage_records` + chained audit) is written after dispatch. A process crash between the provider
  call and the evidence write leaves a billed call without a usage row (the budget reservation remains as the only trace).
  If the evidence write fails, the caller receives `evidence_unavailable` and the result is discarded.
* **M2** — reservations are counters without per-reservation rows: a worker killed between reserve and settle leaves its
  reservation counted (conservative: blocks spend, never allows overspend). Operators reconcile `ai_budget_counters`.
* Retries of one dispatch (max 2) share one reservation, so retried attempts are metered as one call.
* Prompt-injection screening is pattern-based and applies to messages labelled untrusted; the legacy agent-run system
  message embeds the tenant-editable agent purpose as trusted text (same-tenant influence only).
* `check_schema` rejects some malformed schemas with a generic `policy_evaluation_failed` rather than `unsupported_schema`.
* Without PostgreSQL kernel stores (dev/SQLite) the kill switch is process-local.
* Live OpenAI behaviour is unverified until the controlled live test is run with approved credentials.
