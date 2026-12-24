# AURORA - project rules for Claude Code

Project conventions (the owner's personal global rules still apply; they are not repeated here).

- Reply to the owner in Arabic; keep code, identifiers and commit messages in English.
- ADR-0008: `aurora/` (kernel) never imports `backend/`; `backend/` may import `aurora`.
- Never merge, push or deploy without explicit owner approval. Do not commit unrelated files.
- Test infrastructure lives in `scripts/testing/`, `.aurora/testing/`, `docs/05-development/testing/` (start with `TEST_EVIDENCE_MANAGEMENT.md`).

## STRICT TEST REUSE & MINIMUM TEST EXECUTION POLICY

Evidence of a past PASS is stored in `.aurora-test-data/` (git-ignored, persistent across sessions) and is
reusable only while every input (test file, transitive imports, config, environment, lockfiles, command) is
byte-identical. Do not rely on conversational memory for "this already passed".

1. Before running any test: `.venv/Scripts/python scripts/testing/aurora_tests.py plan [--base <ref>|--staged]`
   (dry run, executes nothing). Read the classification per test.
2. Run only what the plan selects: `.venv/Scripts/python scripts/testing/aurora_tests.py run [--base <ref>]`
   (or `--only <test_id>`). Never run raw `pytest`/`vitest` over whole suites to "be safe".
3. REUSED = valid evidence, do not rerun. AFFECTED/NEW = run. REQUIRED_REGRESSION = a security scope changed, run the
   listed targeted tests. BLOCKED (e.g. PostgreSQL without `AURORA_TEST_PG_RUNNER`) = report as blocked, never as passed.
4. Validity is content-based: a new commit alone, or a change to files outside a test's inputs (e.g. documentation),
   does not invalidate its evidence; any byte change to an input (including a comment in an imported module) does.
5. Uncertain impact (dynamic imports, unavailable tooling) is reported UNKNOWN: test that scope, not the repository.
6. Never run full regression merely because a task or phase started. Full runs need a stated justification.
7. `aurora_tests.py status` shows the validity of stored evidence; `baseline set <ref>` fixes the mission baseline.
8. Never hand-edit or commit `.aurora-test-data/`. Imported evidence is trusted only with a verified HMAC.
9. `run` records the evidence of every executed test; nothing else creates PASS evidence.
10. Reports list newly executed tests separately from REUSED evidence (with the evidence id/date), and never claim that a
    test which did not execute in this task passed.
11. Per increment, run: tests for the new functionality, tests directly affected by the change, and integration tests
    only for the interfaces and boundaries it touches. Never restart testing from the beginning after an increment.
12. Widen beyond that only when:
    - a shared interface changes;
    - a security boundary changes;
    - a database migration changes existing behaviour;
    - a dependency change reaches other components;
    - a targeted test reveals a wider regression;
    - a phase acceptance gate explicitly requires it.
    State which of these reasons applies.
13. When a test fails:
    1. diagnose the root cause;
    2. fix the implementation;
    3. rerun the failed test;
    4. rerun the directly affected tests;
    5. widen only if the failure justifies it.
    Never hide, skip or delete a failure.
14. Each increment report lists:
    - new tests;
    - modified tests;
    - the exact tests executed;
    - the reused evidence;
    - tests intentionally not rerun;
    - the reason for the selection;
    - failures and remaining gaps.
15. At phase acceptance, run every new test, the impacted regression tests and the required security and integration
    tests. A full suite runs only when architectural risk or an explicit acceptance requirement justifies it.
16. Result labels, and no others:
    - TARGETED TESTS PASSED
    - IMPACTED REGRESSION TESTS PASSED
    - FULL REGRESSION PASSED (only if the full suite actually executed green)
    - PASS WITH DOCUMENTED TEST GAPS
    - FAIL

17. Change-impact first: map each changed file to the modules that consume it, the contracts, the migrations and the
    security boundaries it touches. A shared import alone does not justify rerunning every importer: filter the
    plan's import-graph AFFECTED set by real behavioural impact, and state why each unit was kept or dropped.
18. Test in this order:
    1. new tests;
    2. tests of the directly changed component;
    3. integration tests for the changed interfaces;
    4. security tests for the trust boundaries touched;
    5. broader runs, only when justified.

    The following are high-risk areas: authn/authz, tenant isolation and RLS, Trust Kernel and Emergency Stop, AI Gateway
    and egress, classification, PII and secrets, task lifecycle and approval, migrations and durable events, sandbox,
    resource limits and cancellation, and provider controls. When a change touches one of them, run its relevant tests,
    never the whole repository.
19. Every test process has an enforceable deadline. On timeout the engine terminates the whole process tree (not only
    the direct child) and records the timeout and the cleanup. No orphaned test workers. Release the database
    sessions, containers and temporary resources a test opened.
20. Read-only repository audits never run tests merely because the audit started. Run tests only to verify a specific
    finding, and modify no source file unless separately authorized.
21. Final reports also include the change-impact analysis and the environmental issues.

Canonical raw commands (what the engine runs): backend `cd backend && PYTHONPATH=../aurora ../.venv/Scripts/python.exe
-m pytest <files> -k "not postgres" -q -p no:cacheprovider`; aurora `.venv/Scripts/python -m pytest <files> -q
-p no:cacheprovider --rootdir aurora -c aurora/pyproject.toml`; frontend `cd frontend && npx vitest run <files>`.
