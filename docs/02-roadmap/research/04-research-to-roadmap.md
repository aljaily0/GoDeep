# 04 - Research-to-Roadmap Bets

**Reconciled (verifier, 2026-12-13):** this file originally used generic phase names because the real plan was not available to the research agent. It has now been reconciled with `docs/01-architecture/enterprise-blueprint/04-implementation-plan.md`. The old generic labels are obsolete; only the real phases below are used. Effort, risk, impact and sources are unchanged. Where a bet spans phases the earliest real phase is first.

Real phases (from the implementation plan): P0 Foundation (repo health, contracts, guardrails); P1 Enterprise Core (tenancy/RLS, `/api/v1`, audit v2, approvals, outbox, trust seed); P2 Agent Platform (execution contract, runtime, tool gateway, sandbox, model gateway, workflow, artifacts, verification in run path, agent eval); P3 Software Engineering Center; P4 Mobile + Complex Systems; P5 AI & Data; P6 Cyber Defense SOC + NOC; P7 Trust & Deployment (separate trust plane, Cosign/SLSA/SBOM, Vault, OPA, deploy adapters, DR); P8 Controlled Evolution.

Key differences from the old assumption: the independent trust plane is P7 (only a "trust seed" ports/in-proc adapter lands in P1 and a verification gate in P2); NOC is merged with SOC in P6; AI & Data is P5; Mobile is P4; Controlled Evolution is P8 (no "Command Center/PLM" phase); there is no hybrid/on-prem packaging or compliance phase in the plan (see bets 16 and 18, flagged as plan gaps).

Scales: Effort S (<1 person-month), M (1-3), L (3-6), XL (6+). Risk and Impact: L/M/H. Source numbers refer to `references.md`.

| # | Bet (research to feature) | Source | Phase | Effort | Risk | Impact | Notes |
|---|---|---|---|---|---|---|---|
| 1 | Verifier independence rules: different model family, deterministic checks first, advisory-only LLM judge, calibration against human labels | [25][26][8] | P1 (verdict/veto ports, trust seed) -> P2 (gate in run path) -> P7 (independent plane) | M | M | H | Core moat. Define as policy, enforce in the plane. |
| 2 | Taint/capability tracking in execution guard (simplified CaMeL): untrusted data cannot reach privileged tool args without policy approval | [16][17] | P2 (tool gateway / execution guard) | L | H (hard to get right, utility loss) | H | Start with a rule engine over data labels, not a custom interpreter. |
| 3 | Injection regression suite in CI (AgentDojo-style) per agent contract | [18] | P2 (fake-LLM injection tests in contract/gateway suites); P7 for CI gating on release | M | L | H | Gate contract changes on attack success rate threshold. |
| 4 | Signed change attestation (in-toto predicate + Cosign) for every agent change/deploy, OPA admission requires it | [41][42][43][44] | P7 (Cosign, SLSA, OPA); P3 for the PR-based change flow it attests | M | L | H | Internal predicate, do not claim standard. |
| 5 | MCP/A2A gateway: allow-listed servers, hash-pinned tool definitions, per-tenant scopes, approval on change | [20][21][22][49] | P2 (tool gateway) | M | M | H | Protocol specs still evolving; keep adapter thin. |
| 6 | Integrate third-party coding agent (OpenHands-class) in sandbox, output untrusted | [2][1] | P3 (Software Engineering Center) | M | M | H | Avoid building own agent. |
| 7 | Deterministic repair pipeline default (localize-repair-validate), agent loops only on escalation | [3] | P3 | M | L | M | Lower cost, easier verification. |
| 8 | Failure-mode labeling of agent traces using MAST taxonomy; feed QA dashboards | [8] | P2 (run records/traces) -> P5 (evals) -> P6 (NOC/QA dashboards) | S-M | L | M | Cheap, high learning value. |
| 9 | Private per-tenant eval sets from real tickets; process-scored (evidence cited) | [33][6][7] | P2 (golden-task suites) -> P3 (repo fixtures) -> P5 (eval regression gates) | M | M | H | Public leaderboards only as smoke tests. |
| 10 | RCA assistant (read-only) with chaos/digital-twin test bench | [31][32][33][34] | P6 (NOC) | L | M | M-H | L0-L1 only; suggestions require evidence links. |
| 11 | Model routing/cascade with per-tenant budgets in LiteLLM layer | [38 (unverified IDs)] | P2 (model gateway) -> P5 (model/prompt registry) | M | L | M | Verify RouteLLM/FrugalGPT before citing. |
| 12 | Hybrid retrieval + reranking in Qdrant; graph retrieval for service/owner/incident graph | [37][39] | P5 (Qdrant ingestion/RAG); service/owner/incident graph in P6 | M | M | M | Per-tenant isolation required. |
| 13 | Defensive SOC assistant: triage, enrichment, ATT&CK mapping, detection drafts; no containment | market [51]; academic gap | P6 (SOC) | L | H (accuracy, liability) | M-H | Replay on customer's own historical alerts first. Do more research first. |
| 14 | Controlled self-evolution, offline: archive of agent/prompt/skill variants gated by frozen external evaluator in sandbox; forbidden-path list (trust roots, approvals, security policy) | [14][15] | P8 (Controlled Evolution) | L | H | M | Human-gated promotion. Narrow to prompts/skills/heuristics. |
| 15 | AlphaEvolve-style optimization on objective-measurable targets (query plans, scheduling, kernels) | [15] | P8 (optional); objective-measurable targets could also fit P5 | L | M | L-M | Optional showcase. |
| 16 | Compliance control mapping (NIST AI 600-1, ISO 42001, EU AI Act logging/oversight) exported from the audit ledger | [45][46][48] | P1 (audit v2 export) then P7 (evidence, key custody, DR); no compliance phase exists in the plan | M | M | H (regulated buyers) | Certification itself postponed; legal review needed. |
| 17 | Optional formal verification tier for tiny critical modules (policy evaluator, approval state machine) | [27][28][29] | after P8 (property-based tests on the approval state machine and policy evaluator in P1/P2 instead) | XL | H | L-M | Likely postpone; use property-based tests instead. |
| 18 | Arabic-first UI/reports and Arabic-capable local model option (Falcon/Jais/ALLaM class) | [54] | cross-cutting, not a plan phase: UI/report localisation from P1; Arabic-capable model options via P5 model registry; on-prem packs have no phase (plan gap) | M | M | H (regional) | Need native-speaker QA; evaluate models on your own Arabic tasks, since rankings are partly self-reported. |
| 19 | Agent memory: tenant-scoped, provenance-tagged, expiring, non-authoritative | [11]; memory sources gap | P2 (runtime) -> P5 (data/retrieval) | M | M | M | Research gap: no verified memory papers this pass. |
| 20 | Skill registry with versioned, tested, signed skills; promotion requires independent verification | [13 (R)] | P2 (registry) -> P7 (signing) -> P8 (promotion gates) | M | M | M | |

## Priority order (do first)

1. Bets 1, 2, 3, 4, 5 (the governed-envelope core, P1 seed, P2, P7).
2. Bets 6, 7, 9 (credible SE center with integration, P3).
3. Bets 8, 16, 18 (cheap, differentiating).
4. Bets 10, 11, 12 (NOC, cost, retrieval).
5. Defer: 13 (until research gap closed), 14, 15, 17.

## Kill criteria and gates (suggested)

- P2 exit (verification in run path) and P7 exit (independent plane): independent verifier blocks >= X% of seeded bad changes in a red-team set with zero fail-open paths. (X to be set by Agent 3/QA.)
- P3 exit: measured reduction in cycle time on a pilot repo versus baseline, with 100% of agent changes carrying attestations.
- Any bet whose evaluator can be modified by the thing it evaluates is automatically rejected.

## Open research tasks (second sprint)

Spotlighting/dual-LLM and OWASP agentic list; ATT&CK/detection-engineering literature; agent memory; Toolformer/AgentCoder/multi-agent debate; LLM property-based and mutation testing; ISO 42001 text; Zero Trust (NIST SP 800-207); confirm EU Omnibus final adoption; verify RouteLLM/FrugalGPT/GraphRAG/Voyager IDs.
