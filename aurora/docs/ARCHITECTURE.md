# AURORA Architecture — Foundation
AURORA separates agent implementations, orchestration/task state, execution
adapters, independent verification, security policy, and deployment operations.
This increment implements typed contracts, a registry, development task state,
single-task orchestration, and a fail-closed verification decision.

## Execution flow
1. Validate a typed TaskSpec.
2. Record it and enforce idempotency.
3. Check declared dependencies.
4. Resolve the agent through the registry.
5. Execute with correlation ID and task-scoped permissions.
6. Record success/failure.
7. Evaluate promotion separately against verification evidence.

Agents cannot approve their own work, modify policy, access signing keys, or deploy.

## Explicit limitations
Task storage is in-memory, not crash durable. Temporal, LangGraph, Redis event
bus, artifact storage, container sandboxing, production verifier, signing,
OPA runtime, security scanners, and deployment executor are not implemented.
Compose provisions development dependencies only; this MVP does not yet connect
the API to PostgreSQL or Redis.
