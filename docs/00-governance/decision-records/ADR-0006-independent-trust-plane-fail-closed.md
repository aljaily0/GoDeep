# ADR-0006: Independent Trust & Verification plane, fail closed, with veto

- Status: Proposed
- Date: 2026-12-13
- Related: `aurora/docs/ADRs/ADR-0002-fail-closed-verification.md` (accepted; reused), `aurora/aurora/verification.py`, `tvcp.py`

## Context
TVCP and `DeploymentGate` fail closed in library form but nothing in `backend/` calls them, and the verifier shares code/process trust with what it verifies.

## Decision
- A `trust` module with ports `VerificationRequest -> Verdict{allow|deny|inconclusive}`; `inconclusive`, timeout, verifier error and missing evidence are all treated as `deny` (extends ADR-0002).
- A `deny` verdict is a veto: callers cannot override it; only a new subject digest can be re-verified. Human override is not a bypass: it creates a separate, audited waiver that itself needs `trust.waive` permission, is time-boxed and cannot cover protected categories (trust roots, security policy, approval rules, signing anchors).
- Evidence is bound to artifact digest + policy version + verifier id; stored append-only with its own DB role. Builders (agents, CI jobs) have no write access to evidence or verifier config.
- Phase 1: in-process adapter; Phase 7: separate deployable with its own identity, DB credentials and network policy.
- The verifier never deploys and never holds signing keys; signing is a separate step performed after an `allow`.

## Consequences
+ Clear control point; testable negative paths.
- Availability coupling: verifier outage blocks promotion (intended); needs HA and an operational runbook.
