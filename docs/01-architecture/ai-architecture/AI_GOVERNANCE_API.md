# AI Governance API: providers, model approval, egress policy, public knowledge (contract v1)

Status: frozen on 2026-12-23 by the lead architect. Implements the backend and admin side of
[EGRESS_FIREWALL.md](EGRESS_FIREWALL.md) and [PUBLIC_KNOWLEDGE_RETRIEVAL.md](PUBLIC_KNOWLEDGE_RETRIEVAL.md).
All routes are under `/api/v1/organizations/{org}`, use RFC 9457 errors, echo `X-Correlation-ID`, and enforce
every permission server-side. No route ever returns a secret, a key, or a secret path.

## 1. Configuration (server-only, existing `Settings` naming)

| Setting | Default | Meaning |
|---|---|---|
| `AURORA_AI_PROVIDERS` | `""` | Comma list among `openai, gemini, groq, openrouter, local`. |
| `AURORA_<P>_MODELS` (`OPENAI`, `GEMINI`, `GROQ`, `OPENROUTER`, `LOCAL_AI`) | `""` | JSON model descriptors (same format as `AURORA_OPENAI_MODELS`). |
| `AURORA_LOCAL_AI_BASE_URL` | `""` | Loopback OpenAI-compatible endpoint, for example `http://127.0.0.1:11434/v1`. |
| `AURORA_AI_EXTERNAL_EGRESS_ENABLED` | `false` | Platform master switch. While false no external provider is ever dispatched, whatever a tenant sets. |
| `AURORA_AI_LOCAL_TIMEOUT_SECONDS` | `300` | Local models on modest hardware are slow; 30..300 (the gateway's hard maximum is 300). |

Provider keys come from the existing secret store paths `ai/providers/<id>/api_key` (Vault in production; environment
variables only in development with `AURORA_AI_ENV_SECRETS=true`: `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`,
`OPENROUTER_API_KEY`).

## 2. Data (migration `0047_ai_governance`, all tables tenant-scoped with FORCE RLS)

- `ai_model_approvals(organization_id, provider_id, model_id, status approved|disabled, capabilities_verified JSON,
  verified_at, decided_by, decided_at, note)`. UNIQUE(org, provider, model). No row = not approved: newly configured
  models never become active on their own.
- `ai_egress_policies(organization_id PK, enabled, allowed_categories JSON, max_query_chars, allowed_providers JSON,
  allowed_url_hosts JSON, private_terms JSON, retrieval_enabled, retrieval_sources JSON, version, updated_by,
  updated_at)`. No row = disabled.
- `ai_egress_audit(id, organization_id, kind query|retrieval, request_id, decision, category, normalized_query,
  query_sha256, query_chars, reasons JSON, detections JSON, provider, host, url, final_url, resolved_ip, content_sha256,
  license JSON, policy_version, actor_user_id, created_at)`. Append-only. Never stores the private original request.

## 3. Routes

| Method and path | Permission | Notes |
|---|---|---|
| `GET /ai-providers` (existing, extended) | security.read | Adds `health: {state, consecutive_failures, retry_at, detail}` per provider and `approval: {status, decided_by, decided_at}` per model, plus `external_egress_enabled` (platform switch). |
| `POST /ai-models/approve` | security.manage | Body `{provider_id, model_id, note}`. Only a model present in configuration can be approved. Audited. |
| `POST /ai-models/disable` | security.manage | Body `{provider_id, model_id, note}`. Audited. |
| `POST /ai-providers/{pid}/disable`, `/enable` | security.manage | **Tenant scope only.** Body `{reason}` (required, 3..500). Changes this organization's switch (`ai_provider_tenant_controls`); never touches the global state or another tenant, and enabling never lifts a global disable (routing needs both switches open). Response `{provider_id, scope: "tenant", global_state, tenant_state, effective_state}`. Audited in the tenant chain (`ai.provider.disabled\|enabled`: actor, role, scope, provider, previous and new state, reason, timestamp, correlation id). |
| `GET /api/v1/platform/ai-providers` | Platform Operator | Global state of every registered provider. |
| `POST /api/v1/platform/ai-providers/{pid}/disable`, `/enable` | Platform Operator | **Global scope.** Body `{reason}` (required). Allowed ONLY for users whose id is in `AURORA_PLATFORM_OPERATOR_USER_IDS`; empty or unparsable list = nobody (403 `platform_operator_required`, fail closed). A tenant owner/admin role grants nothing here. Stored in `ai_provider_global_controls` (durable, read by every worker) and applied to the in-process health registry. Every attempt is recorded in `ai_platform_provider_events` (actor, role `platform_operator`\|`non_operator`, scope, provider, previous/new state, reason, correlation id, timestamp, outcome applied\|denied). A platform action has no tenant, hence no tenant audit chain: this append-only table is its evidence. |
| `GET /ai-egress-policy` | security.read | Policy or the disabled default. |
| `PUT /ai-egress-policy` | security.manage | Body = policy fields; validated (categories from the fixed list, hosts lowercase without scheme, `max_query_chars` 20..400, sources per `SourceEntry`). Version increments. Audited. |
| `GET /ai-egress-audit?cursor&limit&kind&decision` | security.read | Cursor paged, newest first. |
| `POST /knowledge/public-query` (alias `/knowledge/public-query/prepare`) | tasks.update | **Step 1 of 2: never transmits.** Body `{category, query}` or `{private_request}` (normalized locally first). Runs normalization, routing (dry run) and the Egress Firewall decision, then returns `{decision: "confirmation_required", transmitted: false, confirmation_id, expires_at, ttl_seconds, outbound_query, destination: {provider, model, location, host}, leaves_local_environment, notice}`. The id is single-use, expires after 120 s and is stored server-side (`ai_public_query_confirmations`) bound to tenant, user, sha256 of the exact outbound query, provider and model. |
| `POST /knowledge/public-query/confirm` | tasks.update | **Step 2 of 2.** Body `{confirmation_id, query, provider, model}` must match the stored binding byte for byte (same user and tenant, unexpired, unused); any change burns the confirmation (403 `confirmation_invalid` + reasons), another user's attempt is rejected without consuming it. The id is consumed atomically (one UPDATE ... WHERE used_at IS NULL), then the query is dispatched through the gateway PINNED to that provider/model (no re-routing, no fallback); the Egress Firewall still inspects the real outbound call and the tenant policy, platform switch, kill switch, provider switches and allowlists still apply (confirmation never overrides them). Response `{decision, normalized_query, answer \| null, untrusted: true, findings, provider, model}`. Old one-shot response shape is returned only by this step. Denial: 403 `egress_denied` with reasons (never echoes the private text); 503 `external_egress_disabled` / `local_inference_unavailable`. Denial: 403 `egress_denied` with reasons (never echoes the private text); 503 `external_egress_disabled` / `local_inference_unavailable`. |
| `POST /knowledge/retrieve` | tasks.update | Body `{url, purpose: documentation\|code_reference}`. Response = `RetrievedDocument` provenance + sanitized text + code blocks (flagged untrusted, `executable: false`) + license evaluation; the provenance members are also returned flat at the top level. A caller-supplied query string or fragment is refused (`query_not_allowed`: an egress channel the firewall does not inspect). 403 `retrieval_denied` with the stable code(s) in the `reasons` member. |

The admin UI never decides anything: it shows the server's state and sends requests; a disabled button is a
convenience only.

## 4. Backend wiring

- `app/ai_governance_api.py` (router, registered in `app/api.py`), `app/ai_gateway_service.py` (`build_gateway`), migration
  `0047_ai_governance`, models `AIModelApproval`, `AIEgressPolicy`, `AIEgressAudit`.
- `build_gateway` always returns a `GovernedGateway`: a tenant-scoped `GovernedEgressFirewall` (policy row AND the platform
  switch; the organization, repository and project names plus the policy's `private_terms` are the private terms), a
  `ResponseFirewall`, the process-wide `ProviderHealthRegistry`, and a model-approval check against `ai_model_approvals`
  (any error means not approved). The tenant is taken from each request's `tenant_id`, so existing callers are unchanged.
- Every purpose except `public_knowledge` is local-only. A local model must also be approved per organization. When no local
  model is registered, local-only call sites answer 503 `local_inference_unavailable` (legacy planning and codegen keep their
  deterministic fallback). `public_knowledge` prefers an approved local model when one can serve it.
- Problem responses may carry a `reasons` list (detector or stable codes only, never request text).
- `GET /ai-providers` health also reports `available` and `detail` (legacy keys) next to the contract fields.
- Provider control has two independent switches. Global (Platform Operator only) lives in `ai_provider_global_controls` and the
  process health registry; tenant (security.manage) lives in `ai_provider_tenant_controls`. `_TenantView.provider_blocked`
  reads both (any error means blocked) and `model_approved` returns False for every model of a blocked provider, so routing
  cannot select it; a tenant row can never re-open a global disable. Migration `0048_ai_provider_controls` (FORCE RLS on the two
  tenant tables, no RLS on the two platform tables, append-only `ai_platform_provider_events`).
- Public-query confirmation audit trail (no sensitive text beyond what an allowed query already stores): `ai_egress_audit`
  rows `confirmation_created` (approved public query, destination), `confirmation_confirmed`, `confirmation_rejected`
  (hashes/lengths and reason codes only) and the gateway's own `allowed`/`denied` transmission row; chain events
  `ai.public_query.confirmation_created|confirmed|confirmation_rejected|transmitted|transmission_denied`.
- Known limits: a retry of the SAME confirmed query by the gateway (bounded `MAX_RETRIES`) is covered by the one confirmation;
  another worker's in-process registry is not cleared by a platform ENABLE (the durable table is the source of truth for
  disable; a stale in-memory DISABLED on another worker stays blocked, which is fail-safe).
