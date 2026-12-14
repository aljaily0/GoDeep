# References (deduplicated)

Status legend: **V** = link/title/authors appeared in search results this session (abstract-level, not read in full). **S** = secondary/vendor source. **R** = arXiv ID recalled from memory, NOT confirmed by search; verify before citing. Confidence: H/M/L refers to credibility and relevance of the source.
Note: a few arXiv IDs returned by search (26xx.xxxxx, e.g. 2610.xxxxx) were seen only in snippets; open them and confirm before external citation.

## A. Software-engineering agents and benchmarks
1. SWE-agent: Agent-Computer Interfaces Enable Automated Software Engineering. Yang, Jimenez, Wettig, Lieret, Yao, Narasimhan, Press (Princeton). NeurIPS 2024. https://arxiv.org/abs/2405.15793 [V, H]
2. OpenHands: An Open Platform for AI Software Developers as Generalist Agents. Wang et al. ICLR 2025. https://arxiv.org/abs/2407.16741 [V, H]
3. Agentless: Demystifying LLM-based Software Engineering Agents. Xia, Deng, Dunn, Zhang (UIUC). 2024. https://arxiv.org/abs/2407.01489 [V, H]
4. MetaGPT: Meta Programming for a Multi-Agent Collaborative Framework. Hong et al. 2023. https://arxiv.org/abs/2308.00352 [V, H]
5. ChatDev: Communicative Agents for Software Development. Qian et al. ACL 2024. https://arxiv.org/abs/2307.07924 [V, H]
6. SWE-Bench Pro: Can AI Agents Solve Long-Horizon Software Engineering Tasks? Scale AI. 2025. https://arxiv.org/abs/2509.16941 [V, M]; Epoch AI review: https://epoch.ai/benchmarks/swe-bench-pro/review [S, M]
7. SWE-bench Verified status: https://epoch.ai/benchmarks/swe-bench-verified ; https://www.vals.ai/benchmarks/swebench ; Simon Willison note https://simonwillison.net/2026/Feb/19/swe-bench [S, M]
8. Why Do Multi-Agent LLM Systems Fail? (MAST). Cemri, Pan, Yang et al. (UC Berkeley). NeurIPS 2025. https://arxiv.org/abs/2503.13657 [V, H]
9. AgentCoder, SWE-bench original paper, Toolformer, Self-Refine: not searched; [R] only, omitted from tables.

## B. Planning, reflection, tool use, skills
10. ReAct: Synergizing Reasoning and Acting in Language Models. Yao et al. 2022. https://arxiv.org/abs/2210.03629 [V, H]
11. Reflexion: Language Agents with Verbal Reinforcement Learning. Shinn et al. 2023. https://arxiv.org/abs/2303.11366 [V, H]
12. Language Agent Tree Search (LATS). Zhou et al. 2023. https://arxiv.org/abs/2310.04406 [V, H]
13. Voyager (skill library): https://arxiv.org/abs/2305.16291 [R, M; the search returned nothing for it]

## C. Self-evolution
14. Darwin Godel Machine: Open-Ended Evolution of Self-Improving Agents. Zhang, Hu, Lu, Lange, Clune. ICLR 2026. https://arxiv.org/abs/2505.22954 [V, H]
15. AlphaEvolve: A coding agent for scientific and algorithmic discovery. Novikov, Balog, Kohli et al. (Google DeepMind). 2025. https://arxiv.org/abs/2506.13131 ; blog https://deepmind.google/blog/alphaevolve-a-gemini-powered-coding-agent-for-designing-advanced-algorithms/ ; 2026 impact post https://deepmind.google/blog/alphaevolve-impact/ [V, H]

## D. Agent security
16. Defeating Prompt Injections by Design (CaMeL). Debenedetti, Shumailov et al. (Google DeepMind, ETH). 2025. https://arxiv.org/abs/2503.18813 ; code https://github.com/google-research/camel-prompt-injection ; commentary https://simonwillison.net/2025/Apr/11/camel/ [V, H]
17. Operationalizing CaMeL: Strengthening LLM Defenses for Enterprise Deployment. 2025. https://arxiv.org/pdf/2505.22852 [V, M]
18. AgentDojo: A Dynamic Environment to Evaluate Prompt Injection Attacks and Defenses for LLM Agents. Debenedetti et al. NeurIPS 2024. https://arxiv.org/abs/2406.13352 [V, H]
19. Open Challenges in Multi-Agent Security. 2025. https://arxiv.org/pdf/2505.02077 [V, M]
20. Securing the Model Context Protocol (MCP): Risks, Controls, and Governance. 2025. https://arxiv.org/abs/2511.20920 [V, M]
21. Enterprise-Grade Security for MCP: Frameworks and Mitigation Strategies. Narajala, Habler. 2025. https://arxiv.org/abs/2504.08623 [V, M]
22. ETDI: Mitigating Tool Squatting and Rug Pull Attacks in MCP. 2025. https://arxiv.org/abs/2506.01333 [V, M]
23. MCP client tool-poisoning study (7 clients). 2026. https://arxiv.org/abs/2603.22489 [V, M-L]
24. Spotlighting (Microsoft), dual-LLM pattern (Willison), OWASP Top 10 for LLM/Agentic apps: searched, not found in results. Not listed as verified.

## E. Verification, evaluation, testing
25. A Survey on LLM-as-a-Judge. Gu et al. 2024-2026. https://arxiv.org/abs/2411.15594 [V, H]
26. LLMs-as-Judges: A Comprehensive Survey. 2024. https://arxiv.org/abs/2412.05579 [V, M]
27. DafnyPro: LLM-Assisted Automated Verification for Dafny Programs. 2026. https://arxiv.org/abs/2601.05385 [V, M]
28. Generate-check-repair-minimize workflow for LLM Dafny verification. 2026. https://arxiv.org/abs/2601.12845 [V, M-L]
29. Towards AI-Assisted Synthesis of Verified Dafny Methods. 2024. https://arxiv.org/abs/2402.00247 [V, M]
30. Meta ACH (mutation-guided LLM test generation), Verus-based proof work, property-based testing with LLMs: searched, not found. Not listed as verified.

## F. AIOps / SRE
31. RCAgent: Cloud Root Cause Analysis by Autonomous Agents with Tool-Augmented LLMs. Alibaba. 2023. https://arxiv.org/abs/2310.16340 [V, M]
32. OpenRCA benchmark (ICLR 2025). https://proceedings.iclr.cc/paper_files/paper/2025/file/d29b8d53678015079e1d245c023e49d2-Paper-Conference.pdf [V, M]
33. Cloud-OpsBench: Kubernetes digital-twin RCA benchmark. 2026. https://arxiv.org/abs/2603.00468 [V, M]
34. Failure analysis of OpenRCA agents (1,675 runs, 12 pitfalls). 2026. https://arxiv.org/abs/2602.09937 [V, M]
35. OpsAgent: evolving multi-agent system for incident management. 2025. https://arxiv.org/abs/2510.24145 [V, M-L]
36. CloudIR-Bench. 2026. https://arxiv.org/pdf/2610.29185 [V, L: ID seen in snippet only]

## G. RAG, routing, memory (mostly not verified by search)
37. GraphRAG: From Local to Global (Microsoft). https://arxiv.org/abs/2404.16130 [R; cited by a found paper]
38. RouteLLM https://arxiv.org/abs/2406.18665 ; FrugalGPT https://arxiv.org/abs/2305.05176 ; Self-RAG https://arxiv.org/abs/2310.11511 [R; named in a found 2026 RAG-routing paper https://arxiv.org/abs/2604.03455 (V, L)]
39. Graph Retrieval-Augmented Generation: A Survey. https://arxiv.org/abs/2408.08921 [V, M]
40. MemGPT / Mem0 / agent-memory surveys: searched, not found. Not listed as verified.

## H. Supply chain, governance, regulation
41. SLSA / in-toto / Sigstore: SLSA provenance is based on in-toto attestations, signed via Cosign/Fulcio/Rekor. Sources: https://blogs.eclipse.org/post/mika%C3%ABl-barbero/understanding-software-provenance-attestation-roles-slsa-and-toto ; https://handbook.gitlab.com/handbook/engineering/architecture/design-documents/slsa_level_3 [S, M]
42. Analyzing Challenges in Deployment of the SLSA Framework. 2024. https://arxiv.org/abs/2409.05014 [V, M]
43. Generation BOM proposal (AI-code provenance): https://dzone.com/articles/verifiable-provenance-ai-code [S, L]
44. AI supply-chain attestations with in-toto + Sigstore. 2026. https://arxiv.org/abs/2603.28988 [V, L-M]
45. NIST AI 600-1 Generative AI Profile (July 2024). https://nvlpubs.nist.gov/nistpubs/ai/NIST.AI.600-1.pdf [V, H]
46. Bridging AI Risk Frameworks: ISO/IEC 42001, NIST AI RMF and EU AI Act. 2026. https://arxiv.org/pdf/2608.07515 [V, L-M]
47. ISO/IEC 42001 standard text: no primary source found. [UNVERIFIED details]
48. EU Digital Omnibus on AI (provisional agreement 7 May 2026; stand-alone high-risk obligations from 2 Dec 2027, embedded 2 Aug 2028 per law-firm summaries; final adoption/OJ citation not confirmed): https://www.europarl.europa.eu/legislative-train/package-digital-package/file-digital-omnibus-on-ai ; https://cms.law/en/gbr/publication/the-eu-s-digital-omnibus-on-ai-what-the-provisional-agreement-really-changes ; https://knowledge.dlapiper.com/dlapiperknowledge/globalemploymentlatestdevelopments/2026/The-Digital-AI-Omnibus-Proposed-deferral-of-high-risk-AI-obligations-under-the-AI-Act [S, M]

## I. Protocols
49. A2A: LF launch (June 2025) https://linuxfoundation.org/press/linux-foundation-launches-the-agent2agent-protocol-project-to-enable-secure-intelligent-communication-between-ai-agents ; one-year/150 orgs https://linuxfoundation.org/press/a2a-protocol-surpasses-150-organizations-lands-in-major-cloud-platforms-and-sees-enterprise-production-use-in-first-year ; move to AAIF https://aaif.io/blog/a2a-joins-aaif [V, H-M]
50. MCP: specification site not fetched this session; rely on the AAIF reports above.

## J. Market sources (all S, treat as indicative)
51. AI SOC: https://paloaltonetworks.com/cyberpedia/ai-soc-tools-comparison ; https://www.helpnetsecurity.com/2026/06/24/product-showcase-prophet-security-ai-soc-platform ; https://torq.io/blog/sacr-ai-soc-market-report
52. AI SRE: https://betterstack.com/community/comparisons/bits-ai-vs-resolve-ai/ ; https://www.datadoghq.com/product/bits-ai-sre ; https://incident.io/blog/best-resolve-ai-alternatives-2026
53. Coding agents: https://daily.dev/blog/best-ai-coding-agents-comparison/ ; https://www.firecrawl.dev/blog/best-ai-coding-agents
54. Arabic/sovereign LLMs: https://www.tii.ae/node/4013 ; https://counterpointresearch.com/en/insights/middle-east-leads-sovereign-ai-llm-race-in-h1-2026 ; https://enterpriseam.com/menaplus/2026/11/30/why-sovereignty-may-become-the-big-pitch-for-arabic-language-llms/ (rankings are partly self-reported by TII/Counterpoint; one "ban" claim unverified)
