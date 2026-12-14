from datetime import datetime, timedelta, timezone

from aurora.contracts import VerificationEvidence, VerificationStatus
from aurora.execution import HumanApproval, HumanApprovalGate
from aurora.release import (
    CanaryMetrics, ReleaseController, ReleasePolicy, ReleaseState,
    evaluate_canary,
)

DIGEST = "sha256:" + "d" * 64
CHECKS = {
    "static_analysis": True, "tests": True, "dependency_scan": True,
    "security_scan": True, "architecture_policy": True, "artifact_integrity": True,
}


def evidence():
    return VerificationEvidence(
        artifact_digest=DIGEST, status=VerificationStatus.PASSED,
        checks=CHECKS, verifier_id="external-tvcp", signature_verified=True,
    )


def approval(now):
    return HumanApproval(
        artifact_digest=DIGEST, action="deploy:staging", approver="release-manager",
        approved_at=now - timedelta(minutes=1), expires_at=now + timedelta(minutes=10),
        signature="trusted",
    )


def controller():
    return ReleaseController(
        approval_gate=HumanApprovalGate(lambda payload, signature: signature == "trusted")
    )


def test_canary_policy_rejects_low_samples_and_bad_metrics():
    policy = ReleasePolicy(minimum_samples=50)
    result = evaluate_canary(CanaryMetrics(10, 0.0, 10, 1.0), policy)
    assert not result.healthy
    assert any("sample count" in reason for reason in result.reasons)
    invalid = evaluate_canary(CanaryMetrics(100, float("nan"), 10, 1.0), policy)
    assert not invalid.healthy


def test_release_promotes_only_after_verification_approval_and_healthy_canary():
    now = datetime.now(timezone.utc)
    calls = []
    result = controller().release(
        DIGEST, evidence(), approval(now), action="deploy:staging",
        deploy_canary=lambda digest, percent: calls.append(("canary", percent)),
        read_metrics=lambda digest: CanaryMetrics(200, 0.001, 120, 0.9999),
        promote=lambda digest: calls.append(("promote", digest)),
        rollback=lambda digest: calls.append(("rollback", digest)),
    )
    assert result.state == ReleaseState.PROMOTED
    assert calls[0] == ("canary", 10)
    assert calls[1][0] == "promote"


def test_unhealthy_canary_rolls_back_and_never_promotes():
    now = datetime.now(timezone.utc)
    calls = []
    result = controller().release(
        DIGEST, evidence(), approval(now), action="deploy:staging",
        deploy_canary=lambda digest, percent: calls.append("canary"),
        read_metrics=lambda digest: CanaryMetrics(200, 0.2, 900, 0.90),
        promote=lambda digest: calls.append("promote"),
        rollback=lambda digest: calls.append("rollback"),
    )
    assert result.state == ReleaseState.ROLLED_BACK
    assert result.rollback_attempted
    assert calls == ["canary", "rollback"]


def test_missing_approval_blocks_before_any_deployment():
    calls = []
    result = controller().release(
        DIGEST, evidence(), None, action="deploy:staging",
        deploy_canary=lambda *args: calls.append("canary"),
        read_metrics=lambda digest: CanaryMetrics(200, 0, 10, 1),
        promote=lambda digest: calls.append("promote"),
        rollback=lambda digest: calls.append("rollback"),
    )
    assert result.state == ReleaseState.BLOCKED
    assert calls == []


def test_adapter_exception_attempts_rollback_and_fails_closed():
    now = datetime.now(timezone.utc)
    calls = []
    def deploy(digest, percent):
        calls.append("canary")
        raise RuntimeError("adapter failure")
    result = controller().release(
        DIGEST, evidence(), approval(now), action="deploy:staging",
        deploy_canary=deploy,
        read_metrics=lambda digest: CanaryMetrics(200, 0, 10, 1),
        promote=lambda digest: calls.append("promote"),
        rollback=lambda digest: calls.append("rollback"),
    )
    assert result.state == ReleaseState.FAILED
    assert result.rollback_attempted
    assert calls == ["canary", "rollback"]


def test_release_events_are_written_to_hash_chained_audit_log(tmp_path):
    from aurora.tvcp import AuditLog

    now = datetime.now(timezone.utc)
    log = AuditLog(tmp_path / "release-audit.jsonl")
    release_controller = ReleaseController(
        approval_gate=HumanApprovalGate(lambda payload, signature: signature == "trusted"),
        audit_log=log,
    )
    result = release_controller.release(
        DIGEST, evidence(), approval(now), action="deploy:staging",
        deploy_canary=lambda digest, percent: None,
        read_metrics=lambda digest: CanaryMetrics(200, 0.001, 100, 0.9999),
        promote=lambda digest: None,
        rollback=lambda digest: None,
    )
    assert result.state == ReleaseState.PROMOTED
    assert log.verify_chain()
    assert '"event": "release_promoted"' in log.path.read_text(encoding="utf-8")
