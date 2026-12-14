import json
import subprocess
from pathlib import Path

from aurora.contracts import VerificationStatus
from aurora.tvcp import AuditLog, TVCPVerifier, artifact_digest
from aurora.verification import DeploymentGate


def _success_runner(command, timeout):
    return subprocess.CompletedProcess(command, 0, "ok", "")


def test_artifact_digest_is_stable_and_changes_with_content(tmp_path):
    (tmp_path / "a.txt").write_text("one", encoding="utf-8")
    first = artifact_digest(tmp_path)
    assert first == artifact_digest(tmp_path)
    (tmp_path / "a.txt").write_text("two", encoding="utf-8")
    assert first != artifact_digest(tmp_path)


def test_tvcp_requires_signature_even_when_all_checks_pass(tmp_path):
    policy = tmp_path / "policies"
    policy.mkdir()
    policy_file = policy / "deployment-gate.json"
    policy_file.write_text(json.dumps({
        "default": "deny",
        "required_checks": sorted(DeploymentGate.REQUIRED_CHECKS),
        "require_signature_verification": True,
    }), encoding="utf-8")
    verifier = TVCPVerifier(tmp_path, command_runner=_success_runner)
    evidence = verifier.verify_artifact()
    assert evidence.status == VerificationStatus.FAILED
    assert all(evidence.checks.values())
    assert evidence.signature_verified is False
    assert not DeploymentGate().evaluate(evidence.artifact_digest, evidence).allowed


def test_tvcp_passes_only_with_explicit_signature_verifier(tmp_path):
    policy = tmp_path / "policies"
    policy.mkdir()
    (policy / "deployment-gate.json").write_text(json.dumps({
        "default": "deny",
        "required_checks": sorted(DeploymentGate.REQUIRED_CHECKS),
        "require_signature_verification": True,
    }), encoding="utf-8")
    verifier = TVCPVerifier(tmp_path, signature_command=["trusted-verifier"],
                            command_runner=_success_runner)
    evidence = verifier.verify_artifact()
    assert evidence.status == VerificationStatus.PASSED
    assert DeploymentGate().evaluate(evidence.artifact_digest, evidence).allowed


def test_missing_tools_and_policy_fail_closed(tmp_path):
    def missing(command, timeout):
        raise FileNotFoundError(command[0])
    evidence = TVCPVerifier(tmp_path, command_runner=missing).verify_artifact()
    assert evidence.status == VerificationStatus.FAILED
    assert evidence.checks["artifact_integrity"] is True
    assert not evidence.checks["architecture_policy"]


def test_audit_log_detects_tampering(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    log.append({"event": "verification_completed", "allowed": False})
    log.append({"event": "promotion_denied"})
    assert log.verify_chain()
    path.write_text(path.read_text(encoding="utf-8").replace("promotion_denied", "promotion_allowed"), encoding="utf-8")
    assert not log.verify_chain()
