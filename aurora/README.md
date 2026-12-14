# AURORA Foundation (Phase 1 MVP)
AURORA is an additive, isolated foundation inside AI Business OS. This increment
implements typed contracts, an agent interface and registry, task lifecycle
management, dependency-aware orchestration, and a fail-closed verification gate.

## Run
```bash
cd aurora
python -m venv .venv
pip install -e ".[dev]"
pytest
uvicorn aurora.api:app --reload
```

## Safety boundary
Agents do not have deployment authority. Verification evidence must be complete
and bound to the exact artifact digest. Missing, failed, or mismatched evidence
blocks promotion. Production credentials and signing keys are not included.

The task store is in-memory for development only; durable workflow persistence
is a later phase, not a completed capability. See `docs/`.


## Phase 2 agents
See `agent_catalog.json` and `docs/PHASE-2.md`. Build the default registry with `aurora.agent_factory.build_default_registry()`.


## AURORA TVCP (Phase 3)

The independent Trusted Verification & Control Plane is documented in `docs/PHASE-3-TVCP.md`. Run `python scripts/tvcp_verify.py .` from this project directory to evaluate the fail-closed verification gate. A trusted signature verifier must be configured for promotion to be allowed.


## Phase 4 — Secure Execution & CI Verification

See `docs/PHASE-4-SECURE-EXECUTION.md`. `DockerSandboxRunner` provides a
network-disabled, constrained container adapter for explicit argv commands.
`HumanApprovalGate` requires externally verified signatures bound to artifact
digest and protected action. The GitHub Actions workflow verifies AURORA changes
but intentionally does not publish or deploy.


## Phase 5 — Governed Release & Runtime Reliability

`aurora.release.ReleaseController` coordinates digest-bound TVCP evidence, a
trusted human approval, canary deployment, health metrics, promotion and rollback.
It uses injected deployment/metrics adapters and does not contain cloud credentials
or perform infrastructure provisioning. See `docs/PHASE-5-GOVERNED-RELEASE.md`.


## Phase 6 — Distributed Runtime & Persistent Queue

`aurora.distributed.PostgresWorkQueue` adds a durable, lease-based queue with
idempotent enqueue, retry scheduling, lease recovery, and a dead-letter queue.
`AsyncWorker` runs async handlers against claimed work. This is a single-node
PostgreSQL with row-level locking for concurrent workers. Delivery is at-least-once; handlers
must make side effects idempotent. See `docs/PHASE-6-DISTRIBUTED-RUNTIME-AR.md`.


## Phase 9 — Operational Reliability (0.9.0)

راجع `../AURORA_PHASE_9_0.9.0_AR.md` وتقرير التحقق `../AURORA_PHASE_9_VALIDATION_REPORT_AR.md`. أضيفت المراقبة والنسخ المجدول وفصل العامل في Compose؛ لا يتضمن الإصدار PostgreSQL HA أو broker موزعًا.


AURORA 1.0.0 distributed runtime validation: see `../AURORA_PHASE_10_VALIDATION_REPORT_AR.md`.
