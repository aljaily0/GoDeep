# External Data Egress Firewall (AI Gateway kernel)

Owner directive (binding): external AI providers may only receive minimal, generic, explicitly approved PUBLIC
technical queries. They never receive private source code, repository content, internal names/paths/identifiers, stack
traces, secrets, PII, tenant/customer data, prompts or agent memory, not even partially redacted. Default deny, fail
closed, enforced server-side inside `aurora.ai_gateway`, so no caller, retry, fallback, alternate provider or agent can
skip it. Local inference is the foundation; external AI is optional and replaceable.

Code: `aurora/aurora/ai_gateway/` (`egress.py`, `response_firewall.py`, `health.py`, `routing.py`, `gateway.py`,
`providers/hosted.py`). Tests: `aurora/tests/test_ai_gateway_egress*.py`, `test_ai_gateway_providers_hosted.py`,
`test_ai_gateway_health.py`.

## Layers

1. **Kernel purpose rule (routing).** A model with `location == "external"` is a routing candidate only for purpose
   `public_knowledge` (`routing.EXTERNAL_PURPOSES`), only when the host supplied an enabled `EgressFirewall`, only for a
   provider in `EgressPolicy.allowed_providers`, and only when the effective classification is PUBLIC. Every other purpose
   (planning, task_output, software_codegen, summarization, classification, chat, engineering_*, `egress_normalization`,
   any purpose a host registers) is local-only whatever the tenant policy says. Tenant policy checks still run first (their
   reasons are kept in the audit) and can only narrow further.
2. **Request shape (gateway).** `public_knowledge` requires exactly ONE caller message with role `user`, no tools, no
   prompt-registry text, no history, and an `egress_category` from the fixed set. The gateway prepends its own fixed system
   prompt (`PUBLIC_SYSTEM_PROMPT`); callers cannot supply one. Capabilities are text and structured output only (no
   streaming, no tools).
3. **Egress gate on the exact outbound call.** Right before every dispatch the gateway calls
   `EgressFirewall.evaluate_call(call, ...)` on the built `ProviderCall`: in `_open` (per candidate, so every fallback
   provider is checked), again before every attempt inside `_call` (so every retry is checked), after the Emergency Stop
   check. A `GatewayDenied("egress_denied")` is raised on any detection, any exception, an absent or disabled firewall.
   `_egress_gate` also refuses an external descriptor for any purpose outside `EXTERNAL_PURPOSES` even if routing were
   wrong (defence in depth).
4. **Query normalisation (`QueryNormalizer`).** A private request becomes a candidate generic query by a LOCAL model
   through the gateway (purpose `egress_normalization`, local-only, structured output `{category, query}`), then the
   candidate goes through `EgressFirewall.evaluate`. No local model, any failure, non-local provenance or invalid output
   means deny. The original request is never stored or returned: only its sha256 and length.
5. **Response firewall (`ResponseFirewall`).** External output is untrusted data (`untrusted_external=True`): size cap
   (32 KiB), schema validation (`validation.py`), prompt-injection markers (shared `injection_findings` plus the Arabic
   markers of `engineering.inspection`), secret scan (`swe_scan`), URL extraction/classification against the allow-list,
   fenced code extraction (flagged, never run), embedded command detection (`curl|sh`, `powershell -enc`, `rm -rf`,
   `chmod +x`, `pip/npm install` from URLs, ...). Findings in `block_on` (default: oversize, prompt_injection, secret,
   schema_violation) reject the response (`external_response_rejected`); the others are flagged in
   `provenance["external_response"]`. The result type has no permission/approval/execution field, and tool calls from an
   external provider are always rejected.

## Firewall detectors (`EgressFirewall.evaluate`)

Allowed only when NO detector fires and no policy gate fails. Nothing is ever "fixed by redacting".

| Group | Detections |
|---|---|
| Policy | disabled (default), classification not PUBLIC, category not allowed, provider not approved, empty/too long (`max_query_chars`, hard cap 400), more than `max_query_lines` (default 1), not canonical form |
| Source code | def/class/function/import/return/const/let/var/#include patterns, call syntax with arguments, assignments, braces, statement semicolons, arrows, comments, decorators, markup with attributes, code fences/backticks, diff markers, SQL statements, JSON blobs, YAML blocks, indentation, symbol density |
| Traces/logs | `Traceback`, `File "..", line N`, `at x.y(File.java:N)`, `file.py:N`, `Caused by`, exception class with message, timestamps, `[ERROR]`-style levels |
| Secrets | `swe_scan.scan_line`, inspection credential assignment and PEM patterns, JWT, API-key prefixes, `password is ...`, bearer tokens, credentials in URLs, high-entropy tokens |
| Paths | windows, UNC, posix absolute, `~/`, `./`, `$HOME`, `%VAR%`, relative with extension, `a/b/c`, bare file names with source/config extensions (well-known public names such as `package.json`, `pyproject.toml` are exempt) |
| Network | URLs (https only, host must be in `allowed_url_hosts`, no credentials/query/fragment/odd port), bare domains, localhost/`.local/.internal/.corp/.lan/...`, IPv4/IPv6, MAC |
| PII | email, card (Luhn), national id, phone (shared `PiiRedactor` rules) |
| Identifiers | UUIDs, hashes/short SHAs/0x addresses, tenant/customer/account/user ids, the request's own tenant id |
| Private terms | `EgressPolicy.private_terms` + `private_terms_provider(tenant_id)`: case-insensitive, token-boundary, space/snake/kebab/camel/Pascal variants, plural |
| Context leakage | references to our/my codebase, repo, prod, customers, tenants; "attached file/code/log"; chat-template markers; "system prompt", "agent memory", "conversation history" |
| Injection | shared prompt-injection markers in the query |
| Characters | control, format (zero-width, bidi override) and private-use characters |

A detector that raises denies (`detector_error:<name>`); any exception in the firewall denies (`firewall_error`).
`evaluate_call` also verifies the fixed system prompt, exactly two messages, no tools, that the structured-output schema
carries no free text (no `description`/`title`, snake_case property names, short enum values, none matching a private
term, schema name `[A-Za-z0-9_]{1,40}`) and that the correlation header is the request UUID (it cannot carry text).

## Audit

Every request carries `AuditDecision.egress` (new optional field; metadata only) when it was external-eligible:

```
{"decision": "allowed|denied|not_external|denied_before_evaluation", "category", "normalized_query" (ONLY when
 allowed), "query_sha256", "query_chars", "reasons": [...], "detections": [category names], "policy_version",
 "provider", "host", "at"}
```

Denials are audited too. The original private text, and a denied candidate text, are never stored: only the sha256 and the
length. `provenance["egress"]` mirrors it for the caller.

## Provider adapters and health

`providers/hosted.py`: `GeminiAdapter` (Google's officially supported OpenAI-compatible endpoint
`https://generativelanguage.googleapis.com/v1beta/openai/`), `GroqAdapter` (`https://api.groq.com/openai/v1`),
`OpenRouterAdapter` (`https://openrouter.ai/api/v1`; explicit model allow-list = configured descriptors,
`provider: {data_collection: "deny", allow_fallbacks: false}`, returned model must equal the requested one). They reuse the
`OpenAIAdapter` mapping, pin the host (https only, a `base_url` argument must equal the official URL), never follow
redirects, ignore proxy variables, refuse other hosts in a request hook, send `max_tokens`, gate structured output/tools on
the descriptor capabilities and normalise 429/401/403/400/5xx. `health.py`: `ProviderHealthRegistry` (states
AVAILABLE, DEGRADED, RATE_LIMITED, UNAVAILABLE, DISABLED, CONFIGURATION_ERROR; consecutive-failure breaker with open
interval and a single half-open probe); an open breaker removes the provider from routing and dispatch. Retries stay
bounded by the gateway (`MAX_RETRIES`); auth and bad-request are never retried.

## Host wiring (backend)

```
AIGateway(providers, ..., egress_firewall=EgressFirewall(EgressPolicy(enabled=..., allowed_providers=(...),
          private_terms=(...), allowed_url_hosts=(...)), private_terms_provider=..., approver=...),
          response_firewall=ResponseFirewall(ResponseFirewallPolicy(allowed_url_hosts=(...))),
          health=ProviderHealthRegistry(failure_threshold=3, open_seconds=30),
          model_approved=lambda provider_id, model_id: bool)
```

* `model_approved` defaults to "every configured model approved" (backward compatible). Production wiring MUST supply it
  (backed by the model registry); a raising callable means not approved.
* Without `egress_firewall`, or with `EgressPolicy.enabled=False` (default), no external dispatch is possible.
* The tenant AI policy must list `public_knowledge` in `allowed_purposes` and the provider in `allowed_providers`, and
  `external_enabled`. The egress policy independently lists `allowed_providers`.
* Secrets: hosted adapters read `ai/providers/<provider_id>/api_key` through the gateway secret store (unchanged).
* The host should feed `private_terms` / `private_terms_provider` with repository, project, organisation and internal host
  names; this is the main defence against name leakage.

## Verified boundaries (tests)

Synthetic leakage corpus (secrets, code in several languages, traces, paths, identifiers, network, PII, context
references, private terms in several casings, control characters, length) is denied; generic public queries pass; a
fake external provider records ZERO calls for planning, task_output, software_codegen, summarization, classification,
chat, engineering_analysis, engineering_codegen and egress_normalization even when the tenant policy allows them;
multi-message / tools / history / prompt registry for `public_knowledge` are denied; a firewall exception denies; the
Emergency Stop (global, tenant, unreadable state, between retries) blocks before any external call; fallback providers
and retries are re-evaluated; adapters are exercised over `httpx.MockTransport` (host pinning, redirect not followed,
identity mismatch, capability gating, error normalisation); circuit-breaker transitions; model approval.

## Limitations (explicit)

* Detection is heuristic. It cannot prove the absence of leakage: a short, keyword-free, paraphrased or
  natural-language description of private logic (for example "puts 'hello'" style fragments, or prose describing an
  internal algorithm) may pass. The kernel purpose rule, the single-message structure, the local-only default, the
  local normaliser and a conservative `max_query_chars` are the primary controls; the detectors are the last gate.
* Private terms only protect what the host supplies. Unlisted internal names are not recognised.
* False positives are accepted by design (fail closed): `key=value`, `x = y`, dotted IPv4-like versions, `a/b/c`, `now()`.
* Allowed documentation hosts are matched by name; the firewall does not fetch or verify them. URL fetching belongs to the
  separate public-retrieval component.
* The response firewall flags dangerous content; whoever consumes an external answer must still treat it as untrusted
  data and never execute it automatically.
* OpenRouter model identity check is exact string equality; an upstream that returns a dated variant id is rejected.
* No live provider connectivity was verified (all provider tests are mocked).
