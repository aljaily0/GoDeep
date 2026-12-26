# AURORA Incremental Verification & Test Evidence Engine

Goal: never execute a test again when valid evidence exists and nothing relevant changed; never reuse evidence that might be stale.
Stdlib only. Code: `scripts/testing/`. Config: `.aurora/testing/manifest.toml`, `.aurora/testing/evidence-schema.json`.
Local store (git-ignored, persistent): `.aurora-test-data/evidence.sqlite3` and `.aurora-test-data/runs/<run_id>.json`.

## Commands (run from the repo root)

```
.venv/Scripts/python scripts/testing/aurora_tests.py plan   [--worktree|--staged|--base REF] [--all-known] [--profile P] [--scope PATH] [--only ID] [--json] [--verbose]
.venv/Scripts/python scripts/testing/aurora_tests.py run    [same flags] [--timeout S]     # executes ONLY selected units
.venv/Scripts/python scripts/testing/aurora_tests.py status [--profile P] [--json]         # re-validate stored evidence
.venv/Scripts/python scripts/testing/aurora_tests.py baseline set <ref> | show
.venv/Scripts/python scripts/testing/aurora_tests.py export <file> | import <file> [--origin NAME] | forget <test_id>
```
Global flags: `--root`, `--rebuild-store` (renames a corrupt store aside), `--no-cache`. `plan` is a dry run and executes nothing.

## Model

A test unit is `(profile, test file)`; `test_id = <profile>:<repo-relative path>`. Profiles: `backend-sqlite`, `backend-postgres`,
`aurora`, `frontend-vitest`, `frontend-typecheck` (one whole-project unit). Commands are argv lists defined only in the manifest.

## Validity rules

Evidence is VALID only if all hold: schema ok; `record_hash` matches; HMAC verifies (mandatory for imported records); same repository
identity (root commit); last result PASSED; the command the engine would run now hashes the same; test file bytes, every file of the
recomputed transitive dependency closure (membership and content), config files (pytest.ini, conftest chain, vitest/tsconfig...),
environment facts, and lockfiles/requirements are unchanged; dependency analysis is not uncertain; not expired (default 30 days).
Other states: INVALIDATED (with exact reasons: which file/config/package changed), EXPIRED, FAILED, BLOCKED, UNKNOWN.
The commit SHA is recorded but never affects validity (docs-only changes and no-content commits keep evidence).

## Fingerprinting

SHA-256 over raw file bytes (CRLF vs LF is a change; no normalisation). `plan`/`status` may use a hash cache keyed by `(path,size,mtime_ns,ctime_ns,inode)` and say so in their output; `run` (pre- and post-run fingerprints and the validity check that decides REUSED) ALWAYS re-hashes every file, bypassing the cache. Caveat: on Windows `ctime` is the creation time, so the cache is weaker there; do not treat `plan` output from a cached run as proof against deliberate tampering (`--no-cache` makes `plan` re-hash too). Environment facts:
Python implementation/version and installed distributions (python profiles), node version (frontend), platform; env var values are never
stored (only presence booleans or hashes for names allow-listed per profile).

## Dependency analysis

Python: `ast` import graph over `python_roots` plus the importing file's directory; conftest chain and the `__init__.py` chain from the test directory upward (their appearance/removal is an input change); transitive. `import_module("literal")` / `__import__("literal")` resolve like imports, also through aliases (`from importlib import import_module as im`). Any other use of import machinery (`reload`, `find_spec`, `importlib.util`, `runpy.*`, aliases assigned elsewhere, `getattr(m, "import_module")`), bare `exec`/`eval`/`compile`, or an unparsable file marks the unit uncertain (UNKNOWN). TypeScript: repo's own `typescript`
(`ts_imports.mjs`) for imports; literal `vi.mock`/`jest.mock` paths are dependencies; a non-literal `import()`/`require()` marks the unit uncertain; relative imports resolved, bare packages covered by `package-lock.json`; unavailable tooling -> UNKNOWN.
Non-Python runtime data files (JSON fixtures, SQL, templates read at runtime) are invisible to static analysis: declare them in `.aurora/testing/manifest.toml`, per profile with `extra_dependency_globs = ["path/**"]`, or per test with
```toml
[[dependencies]]
tests = ["backend/tests/test_x.py"]   # globs of test paths
files = ["backend/data/**"]           # globs of files they read
```
Declared files are hashed into the test's dependency set, so changing (or adding/removing) one invalidates exactly those tests.

## Selection (planner)

Per unit: NEW (never recorded), AFFECTED (evidence not VALID), REUSED (VALID), REQUIRED_REGRESSION (a security scope's files changed and the
tagged test's evidence is not VALID, or the scope sets `always_rerun_on_change`), BLOCKED (capability missing, e.g. PostgreSQL runner).
Default scope = units whose closure intersects the change set, new/changed test files, uncertain units in the changed area, tagged security tests.
`--all-known` evaluates every unit (still executes only non-REUSED). Units out of scope with stale/no evidence are listed, never called REUSED.
Change set: `--worktree` (default; HEAD vs working tree incl. untracked), `--staged`, `--base REF` (merge-base vs working tree), or the stored baseline.

## Security model

Records are data, never instructions: commands are rebuilt from the manifest. Imports validate schema, repo identity, `record_hash`, and every
path (no absolute/`..`/drive paths); records become usable only with a verified HMAC (`AURORA_TEST_EVIDENCE_KEY`; without it they are stored
as informational UNKNOWN). Output summaries are capped (4 KB) and redacted; the environment is never dumped. A corrupt store yields UNKNOWN for
everything and is never auto-deleted. When `AURORA_TEST_EVIDENCE_KEY` is set, local records are signed at record time and a record without a valid HMAC is UNKNOWN. Without a key, a local store trusts whoever can write to it (same trust as the working tree).

Record selection per test: trusted records only; local beats imported; newest `started_at` wins; if any record with identical input fingerprints FAILED/ERRORED, the failure wins (flaky results are never reused; use `forget <test_id>` after investigating); an unreadable stored row makes the unit UNKNOWN.

## CI artifact flow (not wired; CI pipelines were intentionally not modified)

Proposed: CI runs `run`, then `export evidence.json` with `AURORA_TEST_EVIDENCE_KEY` from secrets and uploads it as an artifact; developers
`import` it. Evidence only transfers when the environment fingerprint matches (same Python and package versions); otherwise it is INVALIDATED.

## PostgreSQL

`backend-postgres` is BLOCKED unless `AURORA_TEST_PG_RUNNER` names a local executable taking `<outfile> <pytest args...>` (and writing results
to the `--junitxml` path it receives). The repository does not contain such a runner; none is invented.

## Limitations

The hash cache (plan/status only) is weaker on Windows (ctime = creation time); per-file results derive from junit/vitest JSON; a timeout kills only the direct child; a whole pytest
invocation shares one process (cross-file state leakage is not modelled); tests that read undeclared data files or use dynamic non-literal
imports may be under-tracked; SKIPPED_ALL files (e.g. only postgres-parametrised tests under `-k "not postgres"`) are never VALID and are
rerun when selected; frontend unit tests do not model `.tsx` runtime assets.
