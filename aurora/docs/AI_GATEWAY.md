# AURORA AI Gateway (Phase 2)

Single, policy-governed entry point for model inference: `aurora.ai_gateway.gateway.AIGateway`.
Shared types: `ai_gateway/contracts.py`. Provider SDKs live only in `ai_gateway/providers/<name>.py`.
Model output is untrusted data: the gateway never executes proposed tool calls and returns no authorisation.

## Pipeline (every step fails closed; any exception in policy evaluation => `policy_evaluation_failed`)
1. Principal present/valid and `principal.tenant_id == req.tenant_id` (`tenant_mismatch`); request shape checked.
2. Emergency stop read (global + tenant). Unreadable => `kill_switch_unavailable`.
3. Task: `TaskResolver.resolve(tenant, task_id)` must confirm ownership (`task_not_in_tenant`); the budget key is the
   resolved key, never caller-chosen. Task-scoped purposes (`task_output`) must name a resolved task (else `task_required`), so a task budget cannot be bypassed by omitting the task; for non-task purposes (planning, codegen, ...) task limits do not apply, tenant limits always do. The purpose is chosen by the hosting service, never by the end user.
4. Agent identity (agent principals): `agent_id == principal.id` (`id@version`), ACTIVE manifest from `ManifestLookup`
   (`agent_not_active`), manifest `data_classification` is a classification floor, `required_features` become required
   capabilities, `min_context_tokens` a routing constraint.
5. Purpose registered (`purpose_not_registered`); capabilities must be allowed for it (`capability_not_permitted`);
   `max_output_tokens` clamped to the purpose cap; schemas checked (`unsupported_schema`).
6. Prompt governance: `prompt_name` resolves only to an APPROVED version (`prompt_not_approved`); its text is prepended
   as a trusted system message, its `classification_floor` raises the class, its `output_schema` is enforced.
7. Classification = max(declared, agent floor, prompt floor, detected). Secret-like text (swe_scan) => RESTRICTED;
   PII (PiiRedactor) => at least CONFIDENTIAL; invalid value => RESTRICTED. Redaction never lowers the class.
8. Prompt security: `injection_findings` over messages with `trusted=False`; tools stripped; blocked unless
   `block_on_injection=False`.
9. Tenant policy / provider policy / routing (below). Nothing authorised => `no_authorized_provider`.
10. Emergency stop re-checked before every candidate, every attempt/retry, and between stream chunks.
11. Budget reserve (atomic) before dispatch; settle after; GuardSession.step(cost) once per request when supplied.
12. Redaction (external + `redact_pii_external`) builds the `ProviderCall`; transmission recorded in provenance.
13. Dispatch: max 2 retries, only `ProviderError.retryable`; `retry_after` honoured up to 10 s; fallback to the next
    routed candidate only on UNAVAILABLE / RATE_LIMITED / NOT_CONFIGURED (nothing was sent for the latter), and only
    candidates that already passed policy for the same data. Streams: no retry/fallback after the first delta.
14. Response validation: 64 KiB cap, JSON parse + schema, tool call name/arguments (`malformed_model_output`).
15. Evidence: `UsageSink.record(UsageRecord)` and `AuditSink.record(AuditDecision)` for allowed/denied/failed.
    Metadata only. A sink failure fails the request (`evidence_unavailable`).

## Routing table
| class | external | local |
|---|---|---|
| PUBLIC | external_enabled, provider+purpose allowed | yes |
| INTERNAL / CONFIDENTIAL | external_enabled AND `max_external_classification` >= class (cap CONFIDENTIAL) | yes |
| RESTRICTED | never | yes |
No tenant policy => external denied. Order: local before external when class >= CONFIDENTIAL, then quality-tier match,
estimated cost (unknown pricing last), `provider_id`, `model_id`. Rejections are recorded with reasons
(`provenance.routing`). Cost-limited budgets reject unpriced models (`cost_unverifiable`).

## Budget semantics
`BudgetLedger.reserve/settle/release`. Reservation = adapter estimate (floored by a char/4 estimate) input + the capped
max output tokens; costs from configured `Pricing` only. Settlement uses provider-reported tokens; if usage is unknown
the full reservation is charged and `usage_source="estimate"`. Limits (`TenantAIPolicy.budgets`):
`tenant_monthly_tokens|cost` (period = UTC month) and `task_tokens|cost`. In-memory ledger is lock-protected; a PG
implementation must use a row lock (`SELECT ... FOR UPDATE`) with the same contract.

## Prompt governance (`model_registry.PromptRegistry`)
Versions carry owner, agent binding, capabilities, schemas, classification floor, injection notes, status
(draft|approved|retired), approval and eval metadata. `approve()` needs a human `user:*` principal that is neither the
owner nor the registrant, plus a passing report sealed by the trusted `EvalGate` for the exact digest. Agents can never
approve, retire or amend. Approved versions are immutable (new version instead). `PromptStore` is the persistence port
(`InMemoryPromptStore` default).

## Known limitations
- Injection screening covers only messages the caller labels `trusted=False`; callers must label untrusted data.
- PII/secret detection is pattern based (retrieval/swe_scan rules); novel formats are missed.
- Token estimates are approximate (chars/4 floor); unknown usage is charged as the full reservation.
- Health is checked per request via `health_check()`; no circuit breaker. No cross-request rate limiting.
- In-memory ledger/sinks/policy/prompt stores are not durable; production ports belong to the backend integration.
- `allowed_purposes` gates external dispatch only; local models need no tenant policy.
- Tools cannot be combined with streaming. Usage cost is computed from configured prices, not provider invoices.
