# Phase 5 — Governed Deployment & Runtime Reliability (0.5.0)

## Delivered

- `ReleaseController` coordinates the independent `DeploymentGate`, a trusted
  `HumanApprovalGate`, canary rollout, health evaluation, promotion and rollback.
- Release decisions remain bound to the exact `sha256:` artifact digest and
  protected action (for example, `deploy:staging`).
- `ReleasePolicy` defines canary percentage, minimum telemetry sample count,
  maximum error rate, maximum p95 latency and minimum availability.
- `evaluate_canary` rejects insufficient samples, out-of-range values, NaN and
  infinite metrics, as well as breached thresholds.
- An unhealthy canary triggers rollback and cannot be promoted. Adapter exceptions
  fail closed and cause a rollback attempt. Rollback failures are surfaced in the
  release result rather than represented as success.
- Optional `AuditLog` records verification, approval, canary, promotion, rollback
  and failure events using the existing hash-chained audit mechanism.

## Release flow

1. Require complete, passed TVCP evidence, matching digest and verified artifact
   signature.
2. Require a valid, externally verified human approval bound to the same digest
   and release action.
3. Deploy only the configured canary percentage through an injected adapter.
4. Read telemetry and enforce sample/error/latency/availability thresholds.
5. Promote only if the canary is healthy; otherwise request rollback.

## Security and operational boundaries

This phase adds a tested release-control state machine, not a turnkey cloud deployer.
No Kubernetes, cloud, registry, monitoring, secret-store or production credentials
are bundled. Operators must implement least-privilege adapters, protect signing
trust anchors, configure durable external audit retention, and validate rollback
behavior in a disposable staging environment before production use. A rollback
request is not proof that infrastructure has completed rollback; adapters must
report failures accurately and operators must monitor resulting service state.

The default policy (10% canary, at least 100 samples, error rate at most 1%, p95
latency at most 500 ms, availability at least 99.9%) is a conservative example and
must be tuned to the service's actual SLOs before operational use.

## Local tests

```bash
cd aurora
python -m pytest -q
```

The tests use in-memory callbacks. They do not perform real deployments or prove
cloud-provider, Kubernetes, telemetry-backend or rollback-adapter integration.
