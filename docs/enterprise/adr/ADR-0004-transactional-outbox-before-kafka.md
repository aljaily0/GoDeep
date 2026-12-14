# ADR-0004: Transactional outbox before Kafka

- Status: Proposed
- Date: 2026-12-13
- Related: existing `backend/app/distributed_runtime.py` (tables `distributed_jobs`, `distributed_outbox`, migration 0020) and `aurora/aurora/distributed.py`

## Context
A PostgreSQL outbox + Redis Streams relay already exists but carries only `ops.noop` jobs. Kafka is in the target wish-list but adds heavy operations.

## Decision
- All domain events are written to an `event_outbox` table in the same transaction as the state change, with envelope `{id, type, version, tenant_id, occurred_at, trace_id, actor, data}`; type naming `aurora.<aggregate>.<event>.v<N>` (e.g. `aurora.task.created.v1`).
- A relay publishes to Redis Streams; delivery is at-least-once; consumers must be idempotent (consumer-side dedupe table keyed by event id).
- Event schemas live in code (Pydantic) with exported JSON Schema; additive changes only within a version.
- Kafka (or Redpanda) is adopted only when: sustained throughput or retention/replay requirements exceed Redis Streams, or a consumer needs long-term replay. Because producers only know the outbox, swapping the relay is a local change.
- Retire the duplicate `aurora/aurora/distributed.py` queue after migration (see ADR-0008).

## Consequences
+ No dual-write bugs; broker choice stays reversible.
- Relay lag must be monitored (metric + alert); outbox cleanup job required.
