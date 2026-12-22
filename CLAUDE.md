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

Canonical raw commands (what the engine runs): backend `cd backend && PYTHONPATH=../aurora ../.venv/Scripts/python.exe
-m pytest <files> -k "not postgres" -q -p no:cacheprovider`; aurora `.venv/Scripts/python -m pytest <files> -q
-p no:cacheprovider --rootdir aurora -c aurora/pyproject.toml`; frontend `cd frontend && npx vitest run <files>`.
