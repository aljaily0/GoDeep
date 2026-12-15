"""Fail-closed staged release control with canary health evaluation and rollback.

This module defines orchestration contracts only. Concrete deployment adapters,
metrics providers, signing trust anchors and credentials remain operator-managed.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Callable

from .contracts import PromotionDecision, VerificationEvidence
from .execution import HumanApproval, HumanApprovalGate
from .ports import InMemoryDecisionLedger
from .principals import normalize_principal
from .trust import ConsumeResult
from .tvcp import AuditLog
from .verification import DeploymentGate

if TYPE_CHECKING:
    from .ports import DecisionLedger
    from .trust import GateDecision, TrustGate


class ReleaseState(StrEnum):
    BLOCKED = "blocked"
    VERIFIED = "verified"
    CANARY_DEPLOYED = "canary_deployed"
    ROLLED_BACK = "rolled_back"
    PROMOTED = "promoted"
    FAILED = "failed"


@dataclass(frozen=True)
class CanaryMetrics:
    sample_count: int
    error_rate: float
    latency_p95_ms: float
    availability: float


@dataclass(frozen=True)
class ReleasePolicy:
    canary_percent: int = 10
    minimum_samples: int = 100
    maximum_error_rate: float = 0.01
    maximum_latency_p95_ms: float = 500.0
    minimum_availability: float = 0.999

    def __post_init__(self) -> None:
        if not 1 <= self.canary_percent <= 99:
            raise ValueError("canary_percent must be between 1 and 99")
        if self.minimum_samples < 1:
            raise ValueError("minimum_samples must be positive")
        if not 0 <= self.maximum_error_rate <= 1:
            raise ValueError("maximum_error_rate must be between 0 and 1")
        if not math.isfinite(self.maximum_latency_p95_ms) or self.maximum_latency_p95_ms <= 0:
            raise ValueError("maximum_latency_p95_ms must be finite and positive")
        if not 0 <= self.minimum_availability <= 1:
            raise ValueError("minimum_availability must be between 0 and 1")


@dataclass(frozen=True)
class CanaryDecision:
    healthy: bool
    reasons: tuple[str, ...]


def evaluate_canary(metrics: CanaryMetrics, policy: ReleasePolicy) -> CanaryDecision:
    reasons: list[str] = []
    if metrics.sample_count < policy.minimum_samples:
        reasons.append("canary sample count is below the minimum")
    if not math.isfinite(metrics.error_rate) or not 0 <= metrics.error_rate <= 1:
        reasons.append("canary error rate is invalid")
    elif metrics.error_rate > policy.maximum_error_rate:
        reasons.append("canary error rate exceeds the policy threshold")
    if not math.isfinite(metrics.latency_p95_ms) or metrics.latency_p95_ms < 0:
        reasons.append("canary p95 latency is invalid")
    elif metrics.latency_p95_ms > policy.maximum_latency_p95_ms:
        reasons.append("canary p95 latency exceeds the policy threshold")
    if not math.isfinite(metrics.availability) or not 0 <= metrics.availability <= 1:
        reasons.append("canary availability is invalid")
    elif metrics.availability < policy.minimum_availability:
        reasons.append("canary availability is below the policy threshold")
    return CanaryDecision(healthy=not reasons, reasons=tuple(reasons))


@dataclass(frozen=True)
class ReleaseResult:
    state: ReleaseState
    artifact_digest: str
    decision: PromotionDecision
    canary: CanaryDecision | None = None
    rollback_attempted: bool = False
    error: str | None = None


class ReleaseController:
    """Coordinate verification, approval, canary, health gate and promotion."""

    def __init__(
        self,
        *,
        approval_gate: HumanApprovalGate,
        policy: ReleasePolicy | None = None,
        audit_log: AuditLog | None = None,
        deployment_gate: DeploymentGate | None = None,
        require_trust: bool = False,
        trust_gate: "TrustGate | None" = None,
        trust_max_age_seconds: float | None = 300.0,
        expected_policy_version: str | None = None,
        decision_ledger: "DecisionLedger | None" = None,
    ) -> None:
        # With require_trust, a decision is only honoured if ``trust_gate.verify_decision``
        # accepts it (HMAC-signed by that gate, unmodified, fresh). Without a gate the decision
        # cannot be verified and is refused (I2A-7).
        # Decisions are single-use (``decision_ledger.consume``) and bound to tenant, approver
        # and (optionally) ``expected_policy_version``. An explicit non-allowed decision always
        # blocks, even when ``require_trust`` is False (I3A-3).
        self.expected_policy_version = expected_policy_version
        self.decision_ledger = decision_ledger or InMemoryDecisionLedger()
        self.trust_gate = trust_gate
        self.trust_max_age_seconds = trust_max_age_seconds
        # require_trust=False keeps legacy behaviour; True makes a TrustGate decision mandatory.
        self.require_trust = require_trust
        self.approval_gate = approval_gate
        self.policy = policy or ReleasePolicy()
        self.audit_log = audit_log
        self.deployment_gate = deployment_gate or DeploymentGate()

    def _audit(self, event: str, digest: str, **details: object) -> None:
        if self.audit_log:
            self.audit_log.append({"event": event, "artifact_digest": digest, **details})

    def release(
        self,
        artifact_digest: str,
        evidence: VerificationEvidence | None,
        approval: HumanApproval | None,
        *,
        action: str,
        deploy_canary: Callable[[str, int], None],
        read_metrics: Callable[[str], CanaryMetrics],
        promote: Callable[[str], None],
        rollback: Callable[[str], None],
        trust_decision: "GateDecision | None" = None,
        tenant_id: str | None = None,
    ) -> ReleaseResult:
        verification = self.deployment_gate.evaluate(artifact_digest, evidence)
        approval_decision = self.approval_gate.evaluate(artifact_digest, action, approval)
        reasons = [*verification.reasons, *approval_decision.reasons]
        if not self.require_trust and trust_decision is not None \
                and getattr(trust_decision, "allowed", False) is not True:
            reasons.append("trust gate denied")      # never ignore an explicit non-ALLOW
            reasons.extend(f"trust gate: {r}" for r in getattr(trust_decision, "reasons", ()))
        if self.require_trust:
            if trust_decision is None:
                reasons.append("trust gate decision is missing")
            elif self.trust_gate is None or not self.trust_gate.verify_decision(
                    trust_decision, self.trust_max_age_seconds):
                reasons.append("trust gate decision could not be verified "
                               "(not issued by the configured gate, modified, or stale)")
            else:
                if not trust_decision.allowed:
                    reasons.extend(f"trust gate: {r}" for r in trust_decision.reasons)
                    if not trust_decision.reasons:
                        reasons.append("trust gate denied")
                if trust_decision.subject_digest != artifact_digest:
                    reasons.append("trust gate decision digest does not match artifact")
                if tenant_id is None or trust_decision.tenant_id != tenant_id:
                    reasons.append("trust gate decision tenant does not match the release tenant")
                if (self.expected_policy_version is not None
                        and trust_decision.policy_version != self.expected_policy_version):
                    reasons.append("trust gate decision policy_version mismatch")
                if approval is not None and trust_decision.approver is not None \
                        and normalize_principal(trust_decision.approver) != \
                        normalize_principal(approval.approver):
                    reasons.append("trust gate decision approver does not match the approval")
                if not reasons:
                    outcome = self.trust_gate.consume_decision(
                        trust_decision, self.decision_ledger, self.trust_max_age_seconds)
                    if outcome == ConsumeResult.REPLAYED:
                        reasons.append("trust gate decision was already used")
                    elif outcome == ConsumeResult.EXPIRED:
                        reasons.append("trust gate decision has expired")
                    elif outcome != ConsumeResult.CONSUMED:
                        reasons.append("trust gate decision could not be consumed "
                                       f"({outcome.value}); denied (fail closed)")
        decision = PromotionDecision(
            allowed=not reasons, reasons=reasons, artifact_digest=artifact_digest
        )
        if not decision.allowed:
            self._audit("release_blocked", artifact_digest, reasons=reasons)
            return ReleaseResult(ReleaseState.BLOCKED, artifact_digest, decision)

        self._audit("release_verified", artifact_digest, action=action)
        canary_decision: CanaryDecision | None = None
        canary_started = False
        try:
            canary_started = True
            deploy_canary(artifact_digest, self.policy.canary_percent)
            self._audit("canary_deployed", artifact_digest,
                        canary_percent=self.policy.canary_percent)
            metrics = read_metrics(artifact_digest)
            canary_decision = evaluate_canary(metrics, self.policy)
            self._audit("canary_evaluated", artifact_digest,
                        healthy=canary_decision.healthy,
                        reasons=list(canary_decision.reasons),
                        metrics={"sample_count": metrics.sample_count,
                                 "error_rate": metrics.error_rate,
                                 "latency_p95_ms": metrics.latency_p95_ms,
                                 "availability": metrics.availability})
            if not canary_decision.healthy:
                rollback(artifact_digest)
                self._audit("release_rolled_back", artifact_digest,
                            reasons=list(canary_decision.reasons))
                blocked = PromotionDecision(
                    allowed=False, reasons=list(canary_decision.reasons),
                    artifact_digest=artifact_digest)
                return ReleaseResult(ReleaseState.ROLLED_BACK, artifact_digest,
                                     blocked, canary_decision, rollback_attempted=True)
            promote(artifact_digest)
            self._audit("release_promoted", artifact_digest, action=action)
            return ReleaseResult(ReleaseState.PROMOTED, artifact_digest,
                                 decision, canary_decision)
        except Exception as exc:
            rollback_attempted = False
            rollback_error = None
            if canary_started:
                rollback_attempted = True
                try:
                    rollback(artifact_digest)
                    self._audit("release_rolled_back", artifact_digest,
                                reason="release adapter raised an exception")
                except Exception as rollback_exc:  # keep failure visible and fail closed
                    rollback_error = f"; rollback failed: {type(rollback_exc).__name__}"
            message = f"release operation failed: {type(exc).__name__}{rollback_error or ''}"
            self._audit("release_failed", artifact_digest, error=message,
                        rollback_attempted=rollback_attempted)
            failed = PromotionDecision(allowed=False, reasons=[message],
                                       artifact_digest=artifact_digest)
            return ReleaseResult(ReleaseState.FAILED, artifact_digest, failed,
                                 canary_decision, rollback_attempted, message)
