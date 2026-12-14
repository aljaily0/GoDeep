from typing import Protocol
from .contracts import PromotionDecision, VerificationEvidence, VerificationStatus

class VerificationProvider(Protocol):
    async def verify(self, artifact_digest: str) -> VerificationEvidence: ...

class DeploymentGate:
    # Decision-only component. It never deploys or controls production credentials.
    REQUIRED_CHECKS = frozenset({
        "static_analysis", "tests", "dependency_scan",
        "security_scan", "architecture_policy", "artifact_integrity",
    })

    def evaluate(self, artifact_digest: str,
                 evidence: VerificationEvidence | None) -> PromotionDecision:
        reasons: list[str] = []
        if evidence is None:
            reasons.append("verification evidence is missing")
        else:
            if evidence.status != VerificationStatus.PASSED:
                reasons.append("verification status is not passed")
            if evidence.artifact_digest != artifact_digest:
                reasons.append("evidence digest does not match candidate artifact")
            missing = self.REQUIRED_CHECKS - evidence.checks.keys()
            if missing:
                reasons.append(f"required checks missing: {', '.join(sorted(missing))}")
            failed = [name for name in self.REQUIRED_CHECKS if evidence.checks.get(name) is not True]
            if failed:
                reasons.append(f"required checks failed: {', '.join(sorted(failed))}")
            if not evidence.signature_verified:
                reasons.append("artifact signature is not verified")
        return PromotionDecision(allowed=not reasons, reasons=reasons,
                                 artifact_digest=artifact_digest)
