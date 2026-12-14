# 01 - Competitive Landscape (AURORA Enterprise)

Research date: 2026-12-13. Method: web search snippets (no deep page-by-page verification). Many sources are vendor blogs, comparison listicles and affiliate-style posts; those are marked **[V]** (vendor/secondary, treat with caution). Anything not confirmed is marked **[UNVERIFIED]**. Pricing and benchmark numbers change fast and must be re-checked before any decision.

## 1. Market map

| Segment | Representative players (as found) | What they do | Strengths | Gaps AURORA can exploit |
|---|---|---|---|---|
| AI coding agents (IDE / CLI / cloud) | Claude Code, OpenAI Codex, GitHub Copilot agent mode, Cursor, Windsurf, Devin, OpenHands (open source) [V] | Write/refactor code, open PRs, run tests; CLI, IDE or cloud-delegate form factors | Frontier-model quality, huge distribution, cheap (~$10-20/month entry; Devin is usage-based ACUs; Copilot moved to AI-credit billing 1 Jun 2026 per one comparison [V]) | Single-vendor model lock-in; governance is bolted on; the agent that writes the code is usually the one that "validates" it; weak evidence trail for regulated buyers; not multi-tenant operations platforms |
| Open agent platforms | OpenHands (MIT, ICLR 2025 paper), SWE-agent (NeurIPS 2024) | Research-grade, self-hostable software agents | Open, auditable, community velocity | No tenancy, no approvals, no trust plane; you must build the enterprise shell |
| Agentic SRE / AIOps | Datadog Bits AI SRE (reported GA Dec 2025 [V]), Resolve AI, PagerDuty (AIOps + SRE agent), incident.io, Traversal, Cleric, Dynatrace Davis, Komodor, Augment Cosmos [V] | Autonomous investigation, RCA, remediation suggestions | Deep telemetry integration; vendor-native data (Datadog) or vendor-neutral reasoning (Resolve) | Mostly "investigate and suggest"; remediation to production rarely carries independent verification + signed evidence; SaaS-first (weak on air-gapped/on-prem sovereignty); pricing per investigation spikes in cascading incidents [V] |
| AI SOC | Dropzone AI, Prophet Security, Torq, Intezer, Radiant (reported acquired by Cribl [V, UNVERIFIED]), Palo Alto and other incumbents' agentic features | Autonomous alert triage, investigation, hunting, detection engineering | Fast MTTR gains claimed; integrates with SIEM/EDR/SOAR | Vendor-claimed accuracy, little independent verification of the agent's verdicts; SaaS data-sharing concerns for regulated/regional buyers; no linkage to engineering/NOC context. Gartner placement of "AI SOC agents" in the 2026 hype cycle conflicts between sources [UNVERIFIED] |
| Agent orchestration frameworks | LangGraph, Temporal (durable execution), LiteLLM (gateway), AutoGen/CrewAI-class frameworks (not researched individually) | Building blocks for agent graphs, durable workflows, model routing | Mature, widely adopted, open | They are libraries, not governed platforms; no veto plane, no tenant policy, no evidence ledger |
| Internal Developer Platforms | Backstage-class portals, Port, Humanitec-class (not researched in this pass) | Service catalog, golden paths | Adoption in platform teams | Little agent governance; AURORA's "Product Lifecycle Management" + Command Center can sit on top or integrate rather than compete |
| Protocol layer | MCP and A2A, both under the Linux Foundation's Agentic AI Foundation (AAIF); A2A v1.0 shipped March 2026, moved to AAIF Aug 2026 (dates differ slightly across sources) | Tool access (MCP) and agent-to-agent comms (A2A) | Becoming de-facto standards, 150+ orgs behind A2A | Protocols deliberately leave authN/authZ policy to implementers; MCP tool-poisoning is a documented attack class. This is exactly where a governed platform adds value |

## 2. Benchmark reality check (important for positioning)

- SWE-bench Verified is reported as **saturated**: Vals.ai (archived snapshot) shows top entries around 96-97% with mini-SWE-agent harness; LLM-Stats shows ~95% as of Dec 2026. The two sources disagree on the leader, and the maintainers earlier estimated a 5-10% error/ambiguity rate. **Implication: do not market AURORA on SWE-bench scores; you cannot beat frontier labs and the metric no longer differentiates.**
- SWE-Bench Pro (Scale AI, arXiv 2509.16941) is harder (initial best ~23%, later <45% under unified scaffold) but Epoch AI's review rates it "Flawed" (30%+ tasks possibly broken). Use with caution.
- Agent benchmark scores in vendor comparisons (e.g. "Claude Code ~80%, Devin high 60s") are not apples-to-apples [V].

## 3. Where the market is converging (so AURORA must at least match it)

1. Model-agnostic gateways and multi-model routing are table stakes.
2. MCP for tool access and A2A for inter-agent messaging.
3. Background / asynchronous agents that open PRs.
4. "AI SRE" and "AI SOC" as autonomous investigators.
5. Usage/credit-based pricing.

## 4. Where the market is weak (AURORA's opening)

1. **Independent verification and veto.** Almost all products let the producing agent (or the same vendor's judge model) approve its own work. MAST (Berkeley) lists "task verification" as one of three major multi-agent failure categories; LLM-as-judge surveys document self-enhancement and position bias. A separate Trust plane that fails closed is a real structural differentiator, not a feature.
2. **Evidence-based change.** Signed provenance (SLSA/in-toto/Cosign) is mature for builds but, as of this research, no adopted standard predicate for AI-authored code exists (only proposals). AURORA can define an internal "agent change attestation" now.
3. **Sovereign / on-prem / hybrid** with local models (incl. Arabic-capable open models such as Falcon, Jais, ALLaM). Most AI SOC/SRE products are SaaS-first.
4. **Cross-domain context**: engineering + NOC + SOC + product in one governed graph. Incumbents are single-domain.
5. **Regional fit**: Arabic UX, regional compliance, data residency. Sovereignty is described by regional analysts as the main pitch for Arabic LLMs [V].

## 5. Threat assessment

- Frontier labs and Microsoft/GitHub/Datadog/Palo Alto can add "governance" features. Their incentive is lock-in to their own models and clouds; AURORA's counter-position is neutrality plus independence of the verifier.
- A small team cannot out-build code agents. The realistic play is: **integrate best-of-breed coding agents (including via MCP/A2A) as untrusted workers inside AURORA's governed envelope.**

## 6. Could not verify

- Exact market size/revenue for AI SOC / AI SRE (no reliable figure found).
- Gartner 2026 Hype Cycle placement for AI SOC agents.
- Radiant/Cribl acquisition detail.
- Real current pricing of any vendor.
- Backstage/Port/Humanitec status in 2026 (not searched).
