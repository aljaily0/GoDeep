# Phase 8 - Controlled Evolution (kernel part)

Module: `aurora/evolution.py`. Tests: `tests/test_evolution.py`. In-process, port-based,
fail-closed, no new dependency, no import of backend (ADR-0008).

## Done (real logic, tested in-process)
- **Proposal scope**: an `EvolutionProposal` carries one candidate agent manifest (a new version
  of an existing ACTIVE agent) plus optional `Change`s of kind `prompt` or `workflow` only.
  Any other kind, a target outside `prompts/` / `workflows/`, or a duplicate target refuses the
  whole proposal. The proposal has a content digest (`sha256:...`) over proposer, tenant, agent,
  base version, candidate manifest and per-change content hashes.
- **Staged rollout**: `submit` (candidate registered + validated, stage SHADOW, no effect) ->
  `advance_to_canary` (needs a passing shadow report) -> `promote` (needs CANARY, a passing
  canary report, a recorded human approval, and an ALLOW verdict). `rollback` retires the
  candidate before promotion, or after promotion restores the previous agent version (ACTIVE
  again), restores prior prompt/workflow content and deprecates the candidate. A failed promotion
  is reverted automatically. Every transition (and every refusal) is appended to
  `TrustEvidenceLog`; an audit failure fails the operation closed.
- **Human approval + verdict bound to the digest**: approver must be a non-agent principal,
  different from the proposer (normalised, so case/spacing/lookalike variants do not help), and
  the approval must name the exact digest. The `TrustGate` verdict must be issued by this gate,
  fresh, ALLOW, for the same digest, subject kind, tenant and approver, and is consumed once
  (replay refused). Verifier errors/timeouts/denials refuse promotion.
- **No widening**: candidate may not raise `autonomy_level` / `max_autonomy_level`, add tools,
  enable network or secret access, lower data classification, change security policy version,
  weaken isolation or raise resource limits. Narrowing is allowed.
- **Protected-path guard**: one immutable `EvolutionPolicy` lists protected patterns (trust
  roots/keys, approvals, security policy, verifier/execution-guard/tool-gateway config, the
  evolution module and policy, CI/repo control files) and protected agent-id patterns (evolution,
  verifier, trust, approval, security, guard agents). Targets are canonicalised first
  (`canonical_target`): NFKC + casefold + confusable folding; traversal, absolute/drive paths,
  percent escapes, stream/link notation, invisible/control characters, trailing dot/space, 8.3
  names and non-foldable non-ASCII are refused outright. Anything un-canonicalisable counts as
  protected. The engine pins the policy digest at construction and halts if it changes.
- **Three layers**
  1. Repo: `check_changeset_paths(paths)` and `python -m aurora.evolution` (paths from argv or
     stdin; exit 1 on a violation) for CI on evolution-authored changesets.
  2. DB: `ProtectedKeyStore` contract (put/delete of a protected or non-canonical key MUST be
     refused) with the fake `GuardedInMemoryStore`.
  3. Runtime: `EvolutionEngine` validates at submit and re-checks each target before writing,
     even if the store is unguarded (tested).

## Fake / test-grade
- `GuardedInMemoryStore` (fake of the DB contract), in-memory ledger, `TrustEvidenceLog`
  (process-local, not durable). Metrics come from a `StageMetricsSource` port; tests use a fake.

## Not done (do not treat as complete)
- **Real DB-layer enforcement (backend)**: NOT done. Needs a DB role/trigger/constraint that
  refuses writes to protected keys independent of application code, and the evolution engine
  running under a DB identity that has no grant on those tables. Only the contract + fake exist.
- CI wiring: `.github/workflows/evolution-guard.yml` runs on pull requests from `evolution/*`
  branches. It uses `pull_request_target`, so the workflow and the checker both come from the BASE
  revision and a pull request cannot weaken the guard it is judged by. No code from the pull
  request is checked out or run; only the names of the changed files are read. It then refuses any protected path (`python -m aurora.evolution`) and any path outside
  `prompts/` and `workflows/`. Human pull requests are not affected. Not done:
  - The workflow has not run on GitHub yet; its YAML is validated and the check was exercised
    locally.
  - Making the check a required status check (branch protection) and a CODEOWNERS file for the
    protected paths are repository settings that need the owner's GitHub teams.
  - Nothing yet forces the evolution system to use `evolution/*` branch names; that belongs to
    whatever opens its pull requests.
- A real `StageMetricsSource`, real shadow traffic mirroring and canary traffic split.
- Authentication of principals: the engine trusts the principal strings/objects it is given;
  the backend must mint them. No approver role allow-list yet (any non-agent, non-proposer
  principal counts as human).
- Durable engine state (proposals live in memory), multi-tenant scoping of engine state, async
  API (`promote` uses `evaluate_sync`; inside a running event loop it fails closed).
- Content of prompts/workflows is not semantically analysed; the verifier port decides.
- Red-team of self-modification and objective-hacking review are NOT performed as a human
  exercise; only the automated negative tests below exist.

## Threat model notes
- Evolution agent tries to edit trust roots/verifier/approval/policy files or the evolution
  code: refused by path policy at submit, re-checked at write, store, and CI check.
- Path tricks (traversal, case, Windows aliases, symlink notation, unicode lookalikes, zero
  width): refused or folded before matching; mixed allowed+protected refuses everything.
- Self-modification via the agent registry: protected agent ids cannot be evolved; the candidate
  may not widen autonomy/tools/permissions; agents cannot approve, advance, promote or roll back.
- Objective hacking: metrics are pulled from an independent port and are bound to the proposal
  digest and stage; the proposer never supplies them. Residual risk: a metrics source that the
  evolving agent can influence (e.g. through the traffic it generates) is not defended here.
- Replay: approvals and verdicts are digest-bound; verdicts are single-use.
- Residual: the proposer can submit many proposals; no rate limit. A compromised human approver
  plus a permissive verifier still promotes; the verifier set is the control.

## Tests
```
.venv/Scripts/python -m pytest -q aurora/tests/test_evolution.py aurora/tests/test_trust_deploy.py \
  aurora/tests/test_agent_platform.py -p no:cacheprovider --rootdir aurora -c aurora/pyproject.toml
```
See the final report of the change for the recorded result.
