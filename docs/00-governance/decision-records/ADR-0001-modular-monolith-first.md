# ADR-0001: Modular monolith first

- Status: Proposed (accept at Phase 0 exit)
- Date: 2026-12-13
- Related: `aurora/docs/ADRs/ADR-0001-modular-boundaries.md` (trust-boundary separation; this ADR extends it, does not replace it)

## Context
The repo has one FastAPI process (`backend/app/api.py`, 2510 lines, ~99 routes) and a separate small library (`aurora/`). The team and test safety net are small; the spec lists many technologies (Temporal, LangGraph, Qdrant, Kafka-class eventing) that tempt early service splitting.

## Decision
Build the platform as a modular monolith: one deployable API image, separate worker entrypoints from the same codebase, logical modules with enforced import contracts (see 02 sec. 3). Extract a module into a service only when one of: independent scaling need proven by metrics, independent trust requirement (the `trust` module, Phase 7), or independent release cadence with a stable contract.

## Consequences
+ Single transaction boundary for outbox, audit, RLS context. Cheaper local dev and testing.
+ Import-linter keeps boundaries honest.
- Discipline required; a boundary violation is a CI failure, not a network failure.
- `trust` is the intended first extraction; it must therefore avoid shared ORM models from day one.

## Alternatives rejected
Microservices now (operational cost, no test net); big-bang restructure of `backend/` (see ADR-0008).
