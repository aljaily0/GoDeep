# 03 - Differentiation Strategy

## 1. Thesis

AURORA should not try to be the smartest coding or SOC agent. Frontier labs and well-funded vendors will always win on raw model capability and benchmark scores (SWE-bench Verified is saturated at ~95%+ per Vals.ai/LLM-Stats, so it no longer separates anyone). AURORA wins by being the **governed envelope** in which any agent, from any vendor, can be trusted to act on real enterprise systems: *"agents are untrusted workers; AURORA is the institution that makes their work admissible."*

## 2. Moats (ranked by defensibility)

1. **Independent Trust & Verification plane with veto, fail-closed.** Research support: MAST puts verification failures among the three main multi-agent failure classes [8]; LLM-judge surveys show self-preference and position bias [25]; CaMeL shows security can be enforced by architecture rather than by the model's good behaviour [16]. Competitors mostly let the producer or same-family judge approve. Moat is architectural and cultural, hard for a model vendor to copy because it requires neutrality.
2. **Evidence-based change and deployment.** Every agent-originated change carries a signed attestation chain (who/what proposed, which contract, which verifier, which human approved, test and scan results) using in-toto/SLSA/Cosign [41]. No adopted standard for AI-code provenance exists yet [43]; being early and concrete is an advantage for regulated buyers (audit, NIST AI 600-1 mapping [45], ISO 42001 readiness).
3. **Sovereign, hybrid, on-prem operation with local/open models.** Most AI SOC and SRE products are SaaS-first. Regional LLMs (Falcon, Jais, ALLaM) and data-residency sensitivity are described as the key regional pitch [54]. Requires the platform to work with swappable models via LiteLLM and fully offline update paths.
4. **Cross-domain context in one governed graph** (engineering + NOC + SOC + product). Incumbents are single-domain. Cheap to claim, expensive to execute; start with two domains only.
5. **Regional fit.** Arabic-first UX (RTL, Arabic reports and approvals), regional compliance mapping. Cheap, genuinely differentiating for Gulf/MENA buyers, but requires native speakers for QA.

## 3. Top recommendations

1. **Make "Trust plane + evidence ledger" the product headline and ship it first.** Demonstrate: an agent proposes a change, a different-family verifier plus deterministic policy check it, a human approves, a signed attestation is stored, and a vetoed change is shown failing closed.
2. **Implement CaMeL-style taint/capability enforcement in the execution guard** (simplified), with an AgentDojo-style injection regression suite in CI [16][18].
3. **Integrate, don't build, the coding agent.** Wrap OpenHands/Claude Code/Codex-class agents behind an AURORA adapter and sandbox; their output is untrusted until verified [2].
4. **Own the evaluation set.** Per-tenant, private, real-ticket regression suites, scored on process and evidence (Cloud-OpsBench style [33]) rather than public leaderboards.
5. **Start with two verticals/centers deeply (Software Engineering and NOC) plus the Command Center; keep SOC strictly defensive at L0-L1 initially.** Breadth across ten centers is a marketing slide, depth in two is a product.

## 4. Build vs integrate vs buy

| Capability | Decision | Rationale |
|---|---|---|
| Trust plane, approvals, audit/evidence ledger, tenancy, agent contracts and execution guard | **Build** (core IP) | This is the moat. Use OPA as policy engine rather than inventing one. |
| Coding agent | **Integrate** (OpenHands, vendor CLIs via adapter) | Cannot out-build frontier labs. |
| Model access | **Integrate** (LiteLLM + local models) | Neutrality, sovereignty. |
| Workflow/durability | **Integrate** (Temporal, LangGraph) | Mature. Do not run both for the same job without need. |
| Identity, secrets, signing | **Integrate** (OIDC IdP e.g. Keycloak-class, Vault, Cosign) | Never roll your own crypto/IdP. |
| Observability | **Integrate** (OpenTelemetry, Prometheus, Grafana) | Standard. |
| Vector/RAG | **Integrate** (Qdrant), build thin tenant-aware layer | |
| SIEM/EDR | **Integrate** with customer's existing; do not build detection infrastructure | |
| Formal verification | **Defer / selective** | Only tiny critical modules; high expertise cost. |
| Self-evolution | **Build narrow, late** | See DGM/AlphaEvolve lessons [14][15]. |
| Mobile engineering agents | **Integrate** vendor tooling; low differentiation | |

## 5. Honest feasibility assessment for a small team

Realistic in the first 12 months: tenancy, audit log, approvals, contracts + guard, a Trust plane v1 (deterministic checks + policy + human), signed evidence, SE center with integrated agent, NOC read-only RCA assistant, Command Center dashboard, Arabic UI.

Unrealistic or should be postponed/cut:
- Ten centers in parallel. Cut to 3 initially; others are design stubs.
- Formal verification of generated code at scale. Postpone.
- Controlled Self-Evolution beyond offline, human-gated experiments on non-critical prompts/skills. Postpone to Phase 7+.
- L4 autonomous deploy for customers. Keep L1-L2 default; L3-L4 only in customer-approved staging with signed evidence.
- Full SOC autonomy/containment. Defensive analysis only first.
- Own mobile native toolchain, own model training, own SIEM. Cut.
- Competing on benchmark scores. Cut.
- Multi-region active-active hybrid. Postpone; single-region + on-prem install first.
- Compliance certifications (ISO 42001, SOC 2) take months and money; plan mappings first, certify later.

## 6. Key risks

| Risk | Impact | Mitigation |
|---|---|---|
| Vendors add governance features (Microsoft/GitHub, Datadog, Palo Alto) | High | Stay neutral and independent; interoperate via MCP/A2A; focus on cross-vendor evidence |
| Verifier itself fails or is gamed (LLM judge bias; collusion across agents) | High | Deterministic checks first; different model families; red-team the verifier; human approval for high risk |
| Prompt injection / MCP tool poisoning | High | Taint tracking, pinned tool definitions, quarantine LLM, regression suite |
| Scope explosion (ten centers) | High | Phase gates, kill criteria |
| Model/commercial changes (pricing, availability, regional restrictions; one unverified report mentions a restriction on a frontier model in the region) | Medium | Model abstraction, local fallbacks |
| Regulatory shifts (EU Omnibus delay uncertain, NIST RMF revision) | Medium | Map controls generically; legal review |
| Cost blow-ups from agent loops | Medium | Per-tenant budgets, routing/cascades, deterministic pipelines (Agentless-style [3]) |
| Evidence of value hard to prove | Medium | Pilot with measured baselines (lead time, MTTR, review burden) |

## 7. Positioning statement (draft)

"The enterprise platform where AI agents do real engineering and operations work under independent verification, with signed evidence for every action, running on your infrastructure, in your language."
