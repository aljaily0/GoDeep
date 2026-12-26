# Claude Code as a governed engineering provider — integration assessment

- **Status:** Assessment only. No code written, no provider enabled, no external call made, no project data sent.
- **Date:** 2026-12-25
- **Sources:** official Anthropic documentation, retrieved 2026-12-25: code.claude.com (headless, cli-reference, authentication, legal-and-compliance, data-usage, zero-data-retention, permissions, hooks, sandboxing, devcontainer, network-config, env-vars, monitoring-usage, llm-gateway, llm-gateway-protocol, agent-sdk overview/quickstart/cost-tracking) and platform.claude.com (Managed Agents self-hosted sandboxes).
- **Scope:** Searches used generic public queries only; no repository content or names were sent.
- **Supersedes:** answer D1 of `FACTORY_DISCOVERY_AND_ARCHITECTURE.md` §13.1. Local-model-only is no longer the end state: Claude Code becomes an **optional** provider behind a provider-independent interface.

## 1. Official integration methods

| Method | What it is | Fit for AURORA |
|---|---|---|
| **Claude Agent SDK** (`claude-agent-sdk` for Python, `@anthropic-ai/claude-agent-sdk` for TypeScript) | Claude Code's agent loop as a library, "in a process you operate". Bundles the Claude Code binary. Built-in file/Bash tools, permissions, hooks, MCP. | **Recommended.** It runs inside AURORA's own isolated container, AURORA owns the process, and the Python SDK matches the backend. |
| **`claude -p` headless CLI** | Non-interactive mode. Relevant flags: `--output-format json/stream-json`, `--json-schema`, `--allowedTools`, `--permission-mode dontAsk`, `--max-turns`, `--max-budget-usd`, `--settings`, `--bare`, `--no-session-persistence`, `--mcp-config`. | Equivalent alternative (same binary). Useful if the SDK is not wanted. |
| **Managed Agents** (platform.claude.com, beta) | Anthropic runs the agent loop. A "self-hosted sandbox" keeps tool execution local, but "tool inputs and outputs still flow to Managed Agents on Anthropic's side". Not ZDR-eligible. | **Not recommended.** The loop and the tool I/O leave AURORA, and the surface is beta. |
| **Claude API** (Messages API with AURORA-defined tools) | AURORA owns the loop and every tool. | Fit for the **analysis roles** (requirements, architecture, documentation), where no file tools are needed. These go through the existing AI Gateway as a provider adapter. |

## 2. Authentication and licensing constraints (quoted)

- **Product use requires API-key or cloud-provider auth.** "Developers building products or services that interact with Claude's capabilities, including those using the Agent SDK, should use API key authentication through Claude Console or a supported cloud provider. Anthropic does not permit third-party developers to offer Claude.ai login into their own applications, or to route requests through Free, Pro, Max, or Ultra plan credentials on behalf of their users." (legal-and-compliance)
  - Agent SDK page: "Unless previously approved, Anthropic does not allow third party developers to offer claude.ai login or rate limits for their products, including agents built on the Claude Agent SDK."
  - **Consequence: AURORA must not use a claude.ai subscription token (`claude setup-token` / OAuth).**
- **Allowed credentials:**
  - an **Anthropic Console API key** (Commercial Terms);
  - **Amazon Bedrock** (`CLAUDE_CODE_USE_BEDROCK`), **Google Vertex AI** (`CLAUDE_CODE_USE_VERTEX`) or **Microsoft Foundry** (`CLAUDE_CODE_USE_FOUNDRY`), each under that provider's terms;
  - an LLM gateway via `ANTHROPIC_BASE_URL` + `ANTHROPIC_AUTH_TOKEN`.
- **Running Claude Code inside product infrastructure:** "preinstalling or running Claude Code in your products or services (e.g. in hosted sandboxes or other agent infrastructure) requires agreeing to our Commercial Terms". The binary must not be modified, and its authentication methods may not be removed.
- **Multi-tenant constraint:** "Customers may not pay for, resell, or intermediate Claude usage on their end users' behalf."
  - If AURORA tenants are **external customers**, each tenant should bring its own Anthropic/cloud account, or the arrangement needs Anthropic's written approval.
  - For **internal use by one organization**, a single organization key is the plain case.
  - **This needs the owner's (and, if external tenants exist, legal) confirmation.**
- **Data handling:**
  - Under Commercial Terms, Anthropic does not train on Claude Code prompts/code.
  - Standard retention is 30 days.
  - ZDR is available to qualified Enterprise accounts on Anthropic's direct platform only (not Bedrock/Vertex/Foundry).
  - Claude Opus 5.6 requires retention unless eligibility is confirmed.
- **Cost reporting:**
  - JSON/SDK results carry `total_cost_usd`, `usage` and per-model usage. These are "client-side estimates, not authoritative billing data".
  - The authoritative figure is the token usage seen by AURORA's own gateway (see §3) or the provider's billing.

## 3. Proposed architecture (provider-independent, sovereign)

```
                    AURORA trust plane (unchanged authority)
Factory station job ──> EngineeringProvider port (aurora kernel, provider-agnostic)
                          ├─ LocalModelProvider      (existing local adapters; future)
                          ├─ ClaudeCodeProvider      (new adapter; optional)
                          └─ HumanPatchProvider      (human-supplied patch)
                                   │ PatchProposal / AnalysisResult (UNTRUSTED)
                                   ▼
            swe_* verifiers -> sandbox build/test -> independent re-run verifier -> human approval
```

1. **Interface.** The kernel already has a `CodingWorker` protocol (`aurora/aurora/swe_workers.py`; ADR-0009: "workers are untrusted, pluggable adapters").
   - It is generalized into an `EngineeringProvider` port with two capabilities:
     - `analyze` (requirements, architecture, UX, documentation: text/JSON out);
     - `produce_change` (code, tests, prototype implementation: patch out).
   - Each provider declares id, version, model family, capabilities, data-classification ceiling, cost model and status (CONFIGURED / UNAUTHORIZED / UNAVAILABLE).
   - `OpenHandsWorker` already follows this NOT_CONFIGURED / UNAVAILABLE pattern.
2. **All model traffic through the AI Gateway.**
   - Claude Code runs with `ANTHROPIC_BASE_URL` pointing at an **AURORA gateway endpoint** that implements the documented gateway protocol (`/v1/messages`, forwarding `anthropic-beta`/`anthropic-version`; `/v1/models` optional).
   - At that endpoint AURORA enforces, per request:
     - tenant authorization;
     - provider authorization (`ai_model_approvals`);
     - data classification and egress policy;
     - secret/PII screening (existing);
     - task and tenant budgets (`ai_budget_counters`);
     - rate limits;
     - kill switch;
     - audit + `ai_usage_records` with the **real token usage**.
   - **The real API key lives only in the gateway's secret store.** The container gets a short-lived, task-scoped AURORA token (`ANTHROPIC_AUTH_TOKEN`) that is useless outside the gateway.
3. **Isolated execution.** Claude Code runs only inside the existing Docker sandbox pattern:
   - non-root, cap-drop ALL, read-only root, resource limits, digest-pinned image;
   - **network restricted to the gateway only** (an internal network with no other route);
   - it works on a **snapshot copy** of the workspace (as `WorkerContext` already does), never the real repository, the host or production credentials.
   - Hardening inside the container (documented settings):
     - managed settings with `permissions` deny-by-default;
     - an allow list for Read/Edit/Write/Glob/Grep;
     - Bash denied or limited to a fixed test command;
     - `disableBypassPermissionsMode`;
     - `denyInsteadOfPrompting`;
     - no MCP servers;
     - `--no-session-persistence`;
     - `DISABLE_TELEMETRY=1`, `DISABLE_ERROR_REPORTING=1`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, `DISABLE_AUTOUPDATER=1` (pinned version);
     - `--max-turns` and `--max-budget-usd` as a second limit under the gateway budget.
   - The official docs state that Claude Code's own Bash sandbox "isn't a security boundary". **The boundary is AURORA's container and network, not Claude Code settings.**
4. **Output handling.**
   - The changed copy is diffed by AURORA into a `PatchProposal` (unified diff).
   - It then goes through the existing `swe_*` verifiers (scope, diff budget, dependency files, secret scan, SBOM delta, tests in a separate sandbox, ruff) and the independent result verifier.
   - The producer principal is `agent:claude-code` (model family `anthropic`). It can never be a verifier or an approver (enforced today by `swe_pipeline.py:341,550-553` and the approvals rule requester ≠ decider).
5. **Data classification.**
   - Each repository and artifact already carries a classification (`engineering_repositories.classification`).
   - The provider declares a ceiling. The gateway refuses any request whose context classification exceeds the tenant policy for that provider.
   - **Default for Claude Code: deny all non-public content until the owner explicitly authorizes a classification level per tenant/repository.**
   - Files matching secret patterns are never sent (existing codegen rule).
6. **Fallback.**
   - If the provider is unavailable or unauthorized, the job keeps its state (`WAITING` with reason `provider_unavailable`/`provider_unauthorized`). An approved local provider is used only if one is configured and declares the capability. Otherwise the operation is reported **unavailable**.
   - No deterministic template replaces a reasoning task, and no output is fabricated.
7. **Control Room.**
   - Per job: provider, model, authorization status, data classification sent, token usage and cost (gateway-measured, with the source labelled), status.
   - Per tenant: budget used and limit.

## 4. Conflict with an earlier owner decision (must be resolved)

The current egress policy, decided earlier by the owner, is:
- private code is never sent to an external AI;
- engineering purposes are local-only;
- external providers receive sanitized public queries only.

It is enforced in `backend/app/ai_gateway_service.py:62-67` (all purposes except `public_knowledge` are local-only).

Sending repository code to Claude Code **contradicts that decision**. It therefore requires an **explicit, documented owner decision** that:
- names which classification levels may go to which provider;
- names for which tenants/repositories this applies;
- confirms that the egress firewall stays default-deny with only the gateway's upstream (`api.anthropic.com` or the chosen cloud endpoint) allowed.

Until then the adapter can be built and tested **with a fake upstream only**.

## 5. Blockers

| # | Blocker | Needed from the owner |
|---|---|---|
| B1 | No Anthropic credential is configured for AURORA. | A Claude Console organization API key, **or** a Bedrock/Vertex/Foundry account, stored only in the gateway secret store. **Not** a claude.ai subscription. |
| B2 | Commercial Terms acceptance for running Claude Code in AURORA infrastructure | Confirmation that the organization accepts the Commercial Terms |
| B3 | Multi-tenant usage | Confirm whether AURORA tenants are internal only. If external tenants exist: bring-your-own-key per tenant, or legal review / Anthropic approval. |
| B4 | Egress/classification policy change (§4) | Explicit decision on which classifications may be sent, and where |
| B5 | Building the sandbox image needs one-time network access to fetch the pinned Claude Code SDK/binary (npm/PyPI/downloads.claude.ai) | Approval for that download |
| B6 | Cost | A monthly budget ceiling per tenant/task before any live call |
| B7 | Windows host | No blocker. Claude Code runs inside the Linux sandbox container. Native Windows is not used (its Bash sandbox does not run there). |

## 6. Increments (nothing external until authorized)

1. **P1 (no external access).**
   - `EngineeringProvider` port + provider registry + status model.
   - Refactor `CodingWorker` to the port (backward-compatible).
   - `HumanPatchProvider`.
   - Control Room provider fields.
   - Tests with fake providers only (labelled FAKE, never shown as production output).
2. **P2 (no external access).**
   - Gateway endpoint implementing the Anthropic Messages gateway protocol, with all governance checks, against a **fake upstream**.
   - Task-scoped tokens.
   - Classification ceiling.
   - Tests: tenant isolation, budget exhaustion, kill switch, secret/PII blocking, classification denial, audit records.
3. **P3 (no external access).**
   - `ClaudeCodeProvider` adapter + sandbox image definition (pinned version) + managed settings.
   - Network restricted to the gateway.
   - Tested against the fake upstream (a recorded/fake Messages responder).
   - The image is built only after B5.
4. **P4 (requires B1–B6).**
   - A single authorized, low-budget live smoke run on a **public, non-confidential** sample repository.
   - Usage and cost reconciled between the gateway and the provider.
   - Then enable per tenant as authorized.
