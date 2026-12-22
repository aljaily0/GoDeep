# Engineering Intelligence (Phase 3) - aurora kernel side

Package `aurora/engineering/`: pure library (no backend imports). Flow: request -> AI interpretation (gateway) ->
authorized read-only inspection (evidence) -> AI plan (gateway) -> deterministic validation -> independent verification.
Approval, persistence and the governed execution request belong to the backend. Execution is Phase 5.

## Threat model of the read-only provider (`repository.py`)
- The registered relative path and every tool path are untrusted. Lexical check (`swe_patch.safe_relpath`: no absolute,
  drive/ADS, backslash, NUL, `.`/`..`, empty segments) then a component-by-component `os.lstat` walk: a symlink,
  junction or any reparse point (`FILE_ATTRIBUTE_REPARSE_POINT`) on ANY component, including the repo directory
  below the root, is `symlink_refused`. The resolved path must stay inside the repository (`path_outside_root`).
- Excluded dirs (`swe_patch.EXCLUDED_DIRS` + `.git`) and protected paths (`swe_verifiers.is_protected_path`: CI, secrets,
  `.env`, keys, Dockerfile/compose ...) are never listed and never read. Consequence: Dockerfile/compose are not visible to
  `build_config` (fail closed).
- Files are opened `"rb"` only; size and NUL (binary) checks; no subprocess, git binary, network or write API exists in the
  package (a test greps for that). Absolute host paths never appear in `describe()`, evidence or snapshots.
- Revision: `.git/HEAD`, loose ref or `packed-refs` read as plain files (hex validated) plus a content hash over sorted
  (path, sha256). Evidence revision = commit, else `content:<hash>`. A dirty tree with an unchanged commit is caught by the
  evidence digests and `content_hash`, not by the commit label.
- Limits: `walk` max 5000 files (`limit_exceeded`), content hash None above 100 MB / 2 MB per file.
- Known gap: a TOCTOU swap of a path component between the `lstat` walk and `open` is not prevented (no `O_NOFOLLOW` on Windows).

## Tools (`inspection.py`)
`repo_metadata, list_directory, read_file (<=400 lines), find_symbols (python ast; js/ts regex heuristic),
search_text (literal 3..100 chars), dependency_manifests, build_config, test_layout, architecture_docs`. The model only
requests them; `InspectionPolicy.authorize` decides (unknown tool, not allowed, schema via `ai_gateway.validation`,
per-tool and global call limits, file and character limits). Denials are recorded as `ToolInvocation(allowed=False)`.
Every excerpt: `redact_output` -> `PiiRedactor` -> `injection_findings` (withheld if any). `EvidenceRef.sha256` is over the
sanitized text; `recompute_evidence` re-derives it (the verifier uses this). For `directory` evidence `end_line` is the
listing limit; `symbol` evidence covers one file's listing.

## Claim classification (`agent.classify_claims`)
`verified_repository_fact` (fact with non-empty, all-known evidence ids), `unverified_hypothesis` (hypothesis, or fact
downgraded), `user_requirement`, `model_inference`, `model_assumption`, `recommendation`. Components with unknown evidence
ids are filtered and flagged `unverified`. The plan doc also carries `requirements` (copied from the interpretation) and
`provenance`; both are covered by `plan_digest`.

## Validation (`plan_validation.py`)
Schema, tenant/task match, step id format/uniqueness, dependency existence, self-dependency, cycles (Kahn), required
fields, per-step verification criteria, capability/permission allow lists (forbidden/unknown = error, execution
capabilities = warning), limits, requirement coverage, safe relative paths, unknown evidence (warning).
Schemas contain no min/max keywords (OpenAI strict mode forbids them); bounds are enforced in code.

## Verifier (`verifier.py`)
`verify_plan` re-reads every cited excerpt from the repository and compares digests, checks revision, claim support and
re-runs `validate_plan`. `verify_execution_request` checks approval binding (digest, version target, granted, human,
not a producer), trace completeness/order and capability containment. Neither trusts the agent.

## Not in scope (Phase 5)
Writing files, patches, shell, builds, tests, git operations, deployment, GitHub/GitLab providers (the
`RepositoryProvider` protocol is the extension point), frontend.
