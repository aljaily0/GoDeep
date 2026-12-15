# Software Engineering Center - Increment 2

Builds on `SOFTWARE_ENGINEERING_CENTER_INCREMENT_1.md` (ADR-0009). Still no LLM, no network, no new
Python dependency (ruff is already a dev dependency). Tests: `aurora/tests/test_swe_center_inc2.py`.
JSON contracts (`aurora.swe-contract/v1`) are unchanged, so no schema regeneration was needed.

## What changed
| Area | Change |
|---|---|
| `execution.DockerSandboxRunner` | added `--memory-swap` = memory limit (no swap escape), `PYTHONDONTWRITEBYTECODE=1` / `HOME=/tmp`, optional `workspace_read_only=True` (bind mount `readonly`; the previous `,rw` suffix was invalid for `docker run --mount` and made every real container run fail with rc 125 - found by this increment's Docker test), and `docker rm -f` after a timeout kill. Already present: digest-pinned image only, `--network=none`, `--read-only` root, `--cap-drop=ALL`, `no-new-privileges`, uid 65532, pids/memory/cpu limits, `--rm`, tmpfs `/tmp`. |
| `swe_scan.py` (new) | pure analysers: secret scan, SBOM delta, ruff runner + findings diff. |
| `swe_verifiers.py` | 4 new verifiers + `DEFAULT_REQUIRED_L1/L2`, `EXTENDED_VERIFIER_IDS`; `build_verifiers(ctx, required)`. `ALL_VERIFIER_IDS` is unchanged (the Increment-1 five). |
| `swe_pipeline.py` | new governed tool `swe_static_analysis` (tool count 7 -> 8); `swe_run_tests` accepts an empty diff = run on the unpatched base; `SoftwareEngineeringCenter(required_l1=, required_l2=, static_select=, static_ignore=, static_timeout=)`. |

## New verifiers (all DETERMINISTIC, bound to one proposal)
- `swe.secret_scan`: scans ONLY added lines. Rules: private keys, AWS key ids, GCP API keys / service-account
  JSON, GitHub (`ghp_`/`github_pat_`...), Slack tokens and webhooks, and generic assignments to names
  containing secret/password/token/api_key/private_key whose value has length >= 12, >= 6 distinct chars and
  Shannon entropy >= 3.3 (placeholders, env/getenv references, identifiers are skipped). Evidence holds
  rule/path/line/line length only - never any part of the value (tested against the evidence bundle, decision
  and message).
- `swe.baseline_fails`: runs the order's test command on the unpatched snapshot copy in the same sandbox.
  rc 0 -> DENY "not a fix: the target test already passes"; rc 5 (nothing collected) -> DENY; timeout or
  docker/exec failure (124/125/126/127) -> INCONCLUSIVE (gate = deny); otherwise ALLOW. Refused without an
  isolated runner, exactly like `swe.tests_pass`.
- `swe.static_analysis`: `python -m ruff check --isolated --select <rules>` on the touched `.py/.pyi` files of
  the base copy and of the patched copy; findings are compared as a multiset on (path, code, message), so
  pre-existing violations that only move lines do not count; any new one -> DENY. Default rules `E9,F`;
  configurable (`static_select`, `static_ignore`, rule codes validated). ruff missing, crashing or
  timing out -> INCONCLUSIVE (never ALLOW). `--isolated` ignores any repo ruff config a patch could edit.
- `swe.dependency_sbom`: evidence item `details.sbom` = `aurora-sbom-delta/v1` (added / removed / changed
  `name -> specifier`, per file) parsed from the +/- lines of `requirements*.txt|.in`, `constraints*.txt` and
  PEP 508 string lists in `pyproject.toml`; other ecosystems are listed under `unparsed_files`. It does not
  gate (permission to change dependency files stays with `swe.dependency_files` / `PatchScope`).

## Required sets
L1 (sandbox-only) keeps the Increment-1 five. L2 requires all nine by default. Override with
`required_l1=` / `required_l2=` (must be subsets of the nine ids). A verifier is built iff it is required, and
a TrustGate requires every listed verifier to ALLOW. Order of execution: cheap pure checks (apply, scope,
budget, dependency files, secrets, sbom), then static analysis, baseline, patched tests.

## Real Docker exercise
Image (pulled once; Docker Hub returned 403 from this network, so the same official image via the GCR
mirror): `mirror.gcr.io/library/python:3.11-slim`, pinned as
`mirror.gcr.io/library/python@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34`.
Opt-in tests (skipped unless `AURORA_RUN_DOCKER_TESTS=1`, `docker` exists and the pinned image is present;
override the image with `AURORA_TEST_DOCKER_IMAGE`):

    set AURORA_RUN_DOCKER_TESTS=1
    .venv\Scripts\python.exe -m pytest aurora/tests/test_swe_center_inc2.py -q -p no:cacheprovider -k docker

They check: full pipeline ALLOW through `DockerTestRunner` (baseline fails, patched passes, container isolation
recorded, flags present, every container removed); no network (connect fails, only `lo`); uid/gid 65532, root FS
read-only, zero effective capabilities, `NoNewPrivs`; read-only workspace option blocks writes (rw allows);
cgroup limits (memory/cpu/pids) read from inside the container, an over-allocation is OOM-killed (rc 137);
a wall-clock timeout returns `timed_out` and leaves no container behind.
Test source is a throwaway copy of the repo (`SweToolbox` scratch), mounted rw by default because test runners
write; use `workspace_read_only=True` when the command needs no writes.

## Limitations
- ruff runs on the host (in the throwaway copy, `--isolated`, scrubbed env); it parses but never executes the
  project, yet it is not itself containerised (the python slim image ships no ruff). Cold start can take ~20 s.
- Baseline cannot tell "fails for the right reason" from "fails because the test does not exist yet" (e.g. a patch
  that adds the test when `allow_test_changes=True`): it only proves the command is red on base.
- Secret scan is regex+entropy only (no verified-live checks, no history scan, no binary/encoded content);
  the diff itself is not redacted by this module.
- SBOM is derived from diff lines only: no transitive resolution, no vulnerability lookup, poetry-style
  `name = "^1"` tables and non-Python ecosystems are not parsed.
- New tool `swe_static_analysis` + `SWE_AGENT_VERSION` 0.2.0: the backend must register/approve/activate the new
  manifest (`swe_center_manifest()`) and re-run `SweToolbox.register`; an old 0.1.0 manifest cannot call the tool
  and L2 orders then fail closed (static analysis DENY).
- Everything in Increment 1's limitations that is not listed above still applies.

## Addendum — timeout cleanup race (found in coordinator re-verification)

Re-running the real-Docker tests under heavy host load left one container in state
`Created`: the CLI timed out before the daemon had created the container, the single
`docker rm -f` ran against nothing, and the daemon then created it anyway.
`DockerSandboxRunner` now retries `rm -f` and confirms absence with `docker inspect`
(bounded: `cleanup_attempts`, `cleanup_backoff_seconds`). If removal cannot be confirmed,
the result's `stderr` says `container removal NOT confirmed: <name>` so the leak is visible.
Unit tests: `test_sandbox_timeout_retries_removal_when_container_is_created_late`,
`test_sandbox_timeout_reports_unconfirmed_removal`. The real-Docker limits test passed
4 of 5 re-runs afterwards with no leftover container; the cause of the one failure was not
captured (suspected: the `< 30 s` wall-clock assertion on a heavily loaded host).
