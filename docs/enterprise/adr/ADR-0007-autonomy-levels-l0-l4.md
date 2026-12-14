# ADR-0007: Autonomy levels L0-L4

- Status: Proposed
- Date: 2026-12-13

## Decision
Every registered agent version has an `autonomy_level`; the effective level for a run is `min(agent level, task level, tenant policy ceiling)`.

| Level | Meaning | Allowed |
|---|---|---|
| L0 | Observe | Read-only analysis, no tools with side effects; output is advice |
| L1 | Propose (default) | Drafts artifacts/plans; every output requires human acceptance |
| L2 | Act with approval (default ceiling) | Side-effect tools allowed only after per-action approval bound to digest/action |
| L3 | Act within guardrails | Pre-approved action classes within budget; post-hoc review; verdict required for artifacts |
| L4 | Autonomous within domain | Only in tenant-opted-in, low-risk domains; continuous verification; instant kill switch; never for protected categories |

Rules: raising a level requires `autonomy.set` + human approval + passing evals; levels never apply to protected paths (trust roots, approvals, security policy, signing, production access control) which always need humans; tenant policy can cap but not exceed platform ceiling; kill switch overrides all levels; changes are audited.

## Consequences
Tool gateway enforces by tool risk class x level. Existing backend behaviour (AI output returns `review_required`) corresponds to L1 and is preserved.
