# AURORA Roadmap

## Phase 1 — Foundation
Typed contracts; Agent interface and registry; in-memory task lifecycle and
idempotency; dependency-aware orchestration; fail-closed verification decision;
FastAPI health/task endpoints; initial policy and tests.

## Phase 2 — Specialized multi-agent ecosystem
Specialized engineering agents with versioned contracts and evaluation suites.

## Phase 3 — Trusted Verification & Control Plane (0.3.0)
Independent fail-closed verification runner, mandatory quality/security checks,
SHA-256 artifact digesting, external signature-verifier integration, deployment
decision gate, and hash-chained audit log.

## Phase 4 — Secure Execution & CI Verification (0.4.0)
Digest-pinned Docker execution adapter with restrictive runtime flags; digest- and
action-bound human approval gate requiring external signature verification;
read-only CI verification workflow; protected deployment actions in policy.
See `PHASE-4-SECURE-EXECUTION.md`.

## Phase 5 — Governed Deployment & Runtime Reliability (0.5.0)
Digest-bound release controller, externally verified human approval, canary health
thresholds, fail-closed promotion, rollback requests, and hash-chained release audit
events. Deployment and telemetry adapters are injected and are not provisioned here.
See `PHASE-5-GOVERNED-RELEASE.md`.

## Remaining work
- Hardened multi-tenant isolation with gVisor/Kata and dedicated worker hosts.
- Durable, tamper-evident approval and audit storage with key rotation.
- Identity federation and independently administered signing trust anchors.
- Real protected staging/canary/production deployment adapters and integration tests.
- Production telemetry integration, SLO dashboards, distributed tracing and alerting.
- Verified rollback completion and disaster-recovery exercises.

## Phase 7 - Trust & Deployment (kernel part, in progress)
Attestation verification port, fail-closed staged deploy gate with SoD and audited break-glass,
rollback, secrets port and DR restore evidence. Cosign (static key, tlog check disabled offline)
and Vault (KV v2, token auth, dev mode) adapters are integration-tested locally; the Kubernetes
deploy adapter is still an untested stub. See `TRUST_DEPLOY_PHASE7.md`.

## Phase 8 - Controlled Evolution (kernel part, in progress)
Agent/prompt/workflow-only proposals, shadow -> canary -> promote with rollback, digest-bound
human approval + TrustGate verdict, no autonomy/tool widening, protected-path guard at repo
(CI check function) and runtime layers. The DB layer is a contract + in-memory fake only; real
backend enforcement, CI wiring, real metrics/canary traffic and the human red-team review are
NOT done. See `EVOLUTION_PHASE8.md`.
