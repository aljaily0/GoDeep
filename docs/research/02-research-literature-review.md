# 02 - Research Literature Review, organized by AURORA area

Numbers in brackets refer to `references.md`. Only sources found in search are listed; confidence reflects credibility and fit (H/M/L). Summaries are from abstracts/snippets, not full reads.

## 1. Software Engineering & Mobile Engineering Centers

| Source | Org / year | Summary | Informs | How AURORA applies it | Conf. |
|---|---|---|---|---|---|
| SWE-agent [1] | Princeton, 2024 | Shows the Agent-Computer Interface (tool design) matters as much as the model. | Software/Mobile Eng. tool layer | Design a small, typed, audited tool API (edit/search/run-test) per center, not raw shell. | H |
| OpenHands [2] | Community/ICLR 2025 | MIT-licensed generalist agent platform with sandboxed runtime. | Build-vs-integrate decision | Integrate OpenHands (or similar) as an *untrusted worker* inside AURORA's sandbox + guard instead of writing a coding agent. | H |
| Agentless [3] | UIUC, 2024 | Fixed localize-repair-validate pipeline matched agents at lower cost; adopted by OpenAI for model showcasing. | Program repair, cost control | Default to deterministic pipelines for L0-L2 tasks; reserve free-form agent loops for hard tasks. Cheaper and easier to verify. | H |
| MetaGPT [4], ChatDev [5] | 2023-24 | Role/SOP-based multi-agent dev teams. Comparison numbers come from MetaGPT's own paper. | Agent contracts/roles | Borrow SOP-as-contract idea for Agent 3's contracts; do not copy "agent company" theatre. | M |
| MAST [8] | UC Berkeley, 2025 | 14 failure modes in 3 classes (design, inter-agent misalignment, verification) from 1,600+ traces. | Trust & Verification, QA center | Use MAST taxonomy as the label set for AURORA's agent-run post-mortems and for eval regression suites. | H |
| SWE-Bench Pro [6], Verified status [7] | Scale/Epoch 2025-26 | Verified is saturated; Pro is harder but disputed quality. | Quality & Independent Verification | Do not chase leaderboards. Build a private, per-tenant eval set from real tickets; keep public benchmarks only as smoke tests. | M |

## 2. Agent planning, reflection and tool use (core agent runtime)

| Source | Summary | Informs | Application | Conf. |
|---|---|---|---|---|
| ReAct [10] | Interleaved reasoning and acting. | Agent runtime in LangGraph | Baseline loop; log every thought/action as trace events into the audit log. | H |
| Reflexion [11] | Verbal self-reflection stored in memory improves retries. | Agent memory, retry policy | Keep reflections as per-task notes, never as authority; reflection output is input to the verifier, not a verdict. | H |
| LATS [12] | MCTS over reasoning/acting paths. | Hard-task planning | Optional, expensive; only for L0 analysis tasks with cost caps. Postpone. | M |
| Voyager skill library [13] | Reusable verified skills. | Skill registry (Agent 3) | Registry of *versioned, signed* skills with tests; skill promotion needs independent verification. Not verified in search. | M |

## 3. Trust & Verification plane, Quality & Independent Verification

| Source | Summary | Application | Conf. |
|---|---|---|---|
| LLM-as-a-Judge surveys [25][26] | Judges show position bias, self-enhancement bias, run-to-run randomness. | Never let a same-family model be the only verifier. Require: different model family, order randomization, deterministic checks first (tests, linters, policy engine), LLM judge only advisory with calibration against human labels. Veto power belongs to deterministic policy (OPA) plus human approval. | H |
| MAST [8] | "Task verification" is a top failure class; includes an LLM-judge pipeline. | Use as checklist for verifier design. | H |
| DafnyPro [27], generate-check-repair [28], AI-assisted Dafny [29] | LLMs can produce verification annotations; the verifier (not the LLM) accepts the result; invariants pruned if not inductive. | Optional formal tier for *critical small modules* (policy evaluators, approval state machines, tenancy filters). The prover is the trust anchor. Postpone beyond Phase 5; narrow scope. | M |
| Mutation testing / property-based testing with LLMs | Searched, no sources found. | Still adopt as engineering practice (mutmut/Hypothesis) to test generated tests; no citation claimed. | n/a |

## 4. Agent security (execution guard, tenancy, tool isolation)

| Source | Summary | Application | Conf. |
|---|---|---|---|
| CaMeL [16][17] | Privileged planner LLM + quarantined LLM; interpreter tracks data provenance (capabilities) and enforces policy; 77% of AgentDojo tasks with provable security vs 84% undefended (v2). | Strongest direct fit for the execution guard: treat untrusted data (tickets, logs, web, repos) as tainted; tainted values cannot flow into privileged tool arguments without policy approval. Implement a simplified "taint + capability" layer in Agent 3's guard first. | H |
| AgentDojo [18] | 97 tasks / 629 security cases; attacks succeed <25% vs best agents; detector reduces to 8%. | Build injection regression suite from AgentDojo-style cases into CI for every agent contract change. | H |
| Multi-agent security challenges [19] | Open problems in agent-to-agent trust. | Threat model for A2A links: agents never trust peers' outputs as instructions. | M |
| MCP security papers [20][21][22][23] | Tool poisoning, rug pulls, tool squatting, privilege escalation; protocol leaves authZ to implementers. | Internal MCP gateway: allow-listed servers, pinned/signed tool definitions (hash-pin descriptions), per-tenant per-agent scopes, human approval on definition change. | M |
| Spotlighting, dual-LLM, OWASP agentic list | Not found in search. | Still apply dual-LLM idea via CaMeL; cite later after verification. | n/a |

## 5. Cyber Defense SOC (defensive only)

Academic evidence retrieved was thin; market sources [51] dominate.
- Market sources describe autonomous triage and investigation without playbooks (Dropzone), investigation plus detection engineering (Prophet), triage-and-closure (Torq). All vendor claims, unverified accuracy.
- Application: keep SOC agents at L0-L1 (analyze, enrich, map to ATT&CK, draft detections); any containment action is L3-L4 with human approval and Trust-plane veto; assets must be on an authorized-scope list enforced by the guard. Measure with a labelled replay set of the customer's historical alerts rather than vendor numbers. Confidence: M (market), L (academic: not retrieved). **Gap: search for ATT&CK-mapping and detection-engineering LLM papers still to do.**

## 6. NOC & Observability, AIOps/RCA

| Source | Summary | Application | Conf. |
|---|---|---|---|
| RCAgent [31] | Tool-augmented agent for cloud RCA, privacy-aware on internal model, used at Alibaba Cloud Flink. | Pattern for on-prem RCA with local models. | M |
| OpenRCA [32] | 335 real failures (Telecom, Bank, Market). | Public eval for the NOC agent. | M |
| Cloud-OpsBench [33] | 452 fault cases, 40 root-cause types on a deterministic Kubernetes digital twin; scores process, not just outcome. | Build an AURORA "chaos twin" and score RCA process (evidence cited) not just answer. | M |
| OpenRCA failure analysis [34] | 1,675 runs, 12 failure types. | Pre-empt known RCA agent pitfalls in guard/eval. | M |
| OpsAgent [35], CloudIR-Bench [36] | Multi-agent incident mgmt; RCA plus mitigation benchmark. | Mitigation scoring; verify IDs before citing. | M-L |

## 7. AI & Data, RAG, memory, routing

Found sources were limited (verification of classic papers is **not** done for this area).
- GraphRAG [37] (ID recalled, cited by a found paper), Graph-RAG survey [39], RAG routing paper [38]: apply hybrid retrieval (BM25 + vector in Qdrant) with reranking first; add graph retrieval only for the "enterprise knowledge graph" (services, owners, incidents) where relationships matter. Per-tenant collections for isolation.
- Routing/cascades (RouteLLM, FrugalGPT [38], recalled IDs; a 2026 paper says classifier routing can halve API cost): implement in LiteLLM layer; route by task class and risk level; cheap model first with verifier escalation. Needs a tenant-level cost budget. Confidence: M-L until verified.
- Agent memory: no verified source. Design memory as tenant-scoped, provenance-tagged, expiring, never trust-bearing.

## 8. Controlled Self-Evolution

| Source | Summary | Application | Conf. |
|---|---|---|---|
| Darwin Godel Machine [14] | Self-modifying coding agent with an archive of variants, validated empirically; SWE-bench 20% to 50%, Polyglot 14.2% to 30.7%; run with sandboxing and human oversight. | Template for the evolution loop: archive of agent versions, empirical gating on a *frozen external benchmark*, sandbox. Caveat: DGM modifies its own agent code; AURORA must forbid modifying trust roots/approvals/security policy and must keep the evaluator outside the evolving set. | H |
| AlphaEvolve [15] | Evolutionary LLM code improvement with automated evaluators; used in production at Google (e.g. Borg scheduling 0.7% compute recovery, per DeepMind). | Use for narrow, machine-checkable optimization targets (query plans, kernels, scheduling heuristics) where an objective evaluator exists. Do not use for open-ended product logic. | H |

Key lesson from both: self-improvement is only as safe as the evaluator; therefore evaluators and trust roots must be immutable to the evolving agent (consistent with the spec).

## 9. Supply chain, evidence-based deployment

- SLSA provenance on in-toto statements, signed with Cosign (Fulcio/Rekor) [41][42]: adopt for every artifact AURORA produces and for every agent-made change.
- No standard predicate exists yet for AI-authored code; a "Generation BOM" is proposed [43], and AI-supply-chain attestation work exists [44]. Opportunity: define an internal predicate (agent id, contract version, model id, prompt/context digests, verifier ids, approver ids) and sign it. Do not claim it is a standard.
- Deployment gate: Cosign verification plus OPA admission policy (deploy only if attestation chain present).

## 10. Governance and regulation

- NIST AI 600-1 GenAI Profile [45]: 12 GenAI-specific risks and 200+ suggested actions mapped to AI RMF functions (Govern, Map, Measure, Manage). Voluntary. Use as control-mapping source for the compliance center and audit exports. NIST AI RMF revision pending (per search).
- ISO/IEC 42001: no primary source retrieved; treat as a certification target for AURORA's own management system and as a customer-demand signal. [UNVERIFIED details]
- Framework reconciliation paper [46] (2026, low-medium confidence) for a unified control taxonomy.
- EU AI Act: provisional Digital Omnibus agreement (7 May 2026) would push stand-alone high-risk obligations to 2 Dec 2027 and embedded to 2 Aug 2028; final adoption not confirmed [48]. AURORA is mostly a "tool for deployers", but outputs used in employment/critical infrastructure contexts can be high-risk. Design for logging, human oversight and traceability regardless of dates. Get legal advice.

## 11. Protocols and interoperability

- MCP and A2A are under AAIF (Linux Foundation); A2A v1.0 March 2026 [49]. Application: expose AURORA agents via A2A and consume external tools via MCP, always through the guard/gateway; AURORA's contracts are the internal authority, protocol cards are projections.

## 12. Research areas with no verified source this pass (do before building)

Toolformer, AgentCoder, multi-agent debate, property-based/mutation testing with LLMs, Spotlighting, OWASP Agentic Top 10, ATT&CK-mapping LLM papers, agent memory (MemGPT/Mem0), LLMOps governance, Zero Trust (NIST SP 800-207), OPA/Vault specifics, ISO 42001 text. Recommend a second research sprint (1 week) targeting these.
