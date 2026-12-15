import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from aurora.execution import (
    DockerSandboxRunner,
    HumanApproval,
    HumanApprovalGate,
    approval_fingerprint,
)


IMAGE = "registry.example/aurora-runner@sha256:" + "a" * 64
DIGEST = "sha256:" + "b" * 64


def test_docker_runner_uses_restricted_container_flags(tmp_path):
    seen = {}

    def runner(command, timeout):
        seen["command"] = command
        seen["timeout"] = timeout
        return subprocess.CompletedProcess(command, 0, "ok", "")

    sandbox = DockerSandboxRunner(tmp_path, image=IMAGE, runner=runner)
    result = sandbox.execute(["python", "-m", "pytest", "-q"])
    command = seen["command"]
    assert result.returncode == 0
    assert "--network=none" in command
    assert "--read-only" in command
    assert "--cap-drop=ALL" in command
    assert "--security-opt=no-new-privileges:true" in command
    assert "--pids-limit" in command
    assert "--memory" in command
    assert "--cpus" in command
    assert "--user" in command
    assert command[-4:] == ["python", "-m", "pytest", "-q"]


@pytest.mark.parametrize("image", ["latest", "repo/image:tag", "repo/image@sha256:bad"])
def test_sandbox_rejects_unpinned_image(tmp_path, image):
    with pytest.raises(ValueError):
        DockerSandboxRunner(tmp_path, image=image)


def test_sandbox_rejects_invalid_argv_and_reports_missing_docker(tmp_path):
    sandbox = DockerSandboxRunner(tmp_path, image=IMAGE, runner=lambda c, t: (_ for _ in ()).throw(FileNotFoundError("docker")))
    with pytest.raises(ValueError):
        sandbox.execute(["python", "bad\x00arg"])          # a real NUL byte (V6-17)
    result = sandbox.execute(["python", "--version"])
    assert result.returncode == 127
    assert "unavailable" in result.stderr


def test_sandbox_accepts_the_literal_text_backslash_x00_and_rejects_a_workspace_path_with_a_comma(tmp_path):
    sandbox = DockerSandboxRunner(tmp_path, image=IMAGE)
    cmd = sandbox.build_command(["python", "-c", "print('\\x00')"])   # four characters, not a NUL
    assert cmd[-1] == "print('\\x00')"
    bad = tmp_path / "a,readonly"
    bad.mkdir()
    with pytest.raises(ValueError, match="comma"):
        DockerSandboxRunner(bad, image=IMAGE)


def test_human_approval_is_bound_to_digest_action_and_trusted_signature():
    now = datetime.now(timezone.utc)
    approval = HumanApproval(
        artifact_digest=DIGEST,
        action="deploy:staging",
        approver="release-manager",
        approved_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(minutes=5),
        signature="signed-approval",
    )
    gate = HumanApprovalGate(lambda payload, signature: signature == "signed-approval" and b"deploy:staging" in payload)
    assert gate.evaluate(DIGEST, "deploy:staging", approval, now=now).allowed
    assert not gate.evaluate(DIGEST, "deploy:production", approval, now=now).allowed
    assert not gate.evaluate("sha256:" + "c" * 64, "deploy:staging", approval, now=now).allowed
    assert approval_fingerprint(approval).startswith("sha256:")


def test_human_approval_fails_closed_when_missing_expired_or_bad_signature():
    now = datetime.now(timezone.utc)
    gate = HumanApprovalGate(lambda payload, signature: False)
    assert not gate.evaluate(DIGEST, "release", None, now=now).allowed
    expired = HumanApproval(
        artifact_digest=DIGEST, action="release", approver="operator",
        approved_at=now - timedelta(hours=2), expires_at=now - timedelta(hours=1),
        signature="untrusted",
    )
    decision = gate.evaluate(DIGEST, "release", expired, now=now)
    assert not decision.allowed
    assert any("not currently valid" in reason for reason in decision.reasons)
    assert any("not trusted" in reason for reason in decision.reasons)


def test_sandbox_timeout_requests_container_termination(tmp_path):
    calls = []

    def runner(command, timeout):
        calls.append(command)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(command, timeout)
        return subprocess.CompletedProcess(command, 0, "killed", "")

    sandbox = DockerSandboxRunner(tmp_path, image=IMAGE, timeout_seconds=2, runner=runner)
    sandbox.sleep = lambda seconds: None
    result = sandbox.execute(["python", "-c", "pass"])
    assert result.timed_out
    assert result.returncode == 124
    assert calls[1][:2] == ["docker", "kill"]
    assert calls[1][2].startswith("aurora-job-")


def test_sandbox_timeout_retries_removal_when_container_is_created_late(tmp_path):
    # Race seen under load: the CLI times out before the daemon creates the container,
    # the first `rm -f` finds nothing, and the container then appears (state Created).
    calls = []
    inspections = iter([0, 0, 1])          # exists, still exists, then gone

    def runner(command, timeout):
        calls.append(command)
        if command[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(command, timeout)
        if command[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(command, next(inspections), "", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    sandbox = DockerSandboxRunner(tmp_path, image=IMAGE, timeout_seconds=2, runner=runner)
    sandbox.sleep = lambda seconds: None
    result = sandbox.execute(["python", "-c", "pass"])
    assert result.timed_out and result.returncode == 124
    assert [c[:2] for c in calls].count(["docker", "rm"]) == 3
    assert "NOT confirmed" not in result.stderr


def test_sandbox_timeout_reports_unconfirmed_removal(tmp_path):
    def runner(command, timeout):
        if command[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(command, timeout)
        return subprocess.CompletedProcess(command, 0, "", "")   # inspect always finds it

    sandbox = DockerSandboxRunner(tmp_path, image=IMAGE, timeout_seconds=2, runner=runner)
    sandbox.sleep = lambda seconds: None
    result = sandbox.execute(["python", "-c", "pass"])
    assert result.timed_out and "removal NOT confirmed" in result.stderr
