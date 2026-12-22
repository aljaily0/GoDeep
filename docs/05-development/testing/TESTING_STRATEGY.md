# Testing strategy: reuse, run, regress

| Situation | Action |
|---|---|
| No relevant change; evidence VALID | Reuse. Do not run. |
| Test file or a transitive dependency changed | Run only the affected tests. |
| Config / environment / lockfile / command changed | Evidence is INVALIDATED for the affected profile; run those units. |
| Docs-only change, or commit with no content change | Reuse (commit SHA is informational only). |
| Dependency analysis uncertain (dynamic import, tool missing) | Run the uncertain unit(s) only. |
| Security-scope file changed (RLS, authn/authz, trust, audit) | Run the tagged targeted regression (REQUIRED_REGRESSION). |
| Profile cannot run here (PostgreSQL runner absent) | BLOCKED; report honestly, never PASS. |
| New phase / new task starts | Nothing is rerun by default. |

Full regression needs an explicit justification (release candidate, broad infrastructure or toolchain change).
Workflow: `plan` -> `run` -> read results. Details: `TEST_EVIDENCE_MANAGEMENT.md`.
