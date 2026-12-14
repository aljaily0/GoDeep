"""Restricted container execution and digest-bound human approval controls.

This module does not deploy artifacts or manage production credentials. The Docker
daemon and the configured image remain trusted infrastructure dependencies.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from uuid import uuid4
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

from .contracts import PromotionDecision

Command = Sequence[str]
CommandRunner = Callable[[Command, float], subprocess.CompletedProcess[str]]
_DIGEST_IMAGE = re.compile(r"^[^\s@]+@sha256:[a-f0-9]{64}$")


@dataclass(frozen=True)
class SandboxResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


class DockerSandboxRunner:
    """Run argv inside a pinned, network-isolated, least-privilege Docker container."""

    def __init__(
        self,
        workspace: str | Path,
        *,
        image: str,
        timeout_seconds: float = 300,
        memory_limit: str = "1g",
        cpu_limit: str = "1.0",
        pids_limit: int = 128,
        runner: CommandRunner | None = None,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        if not self.workspace.is_dir():
            raise ValueError("workspace must be an existing directory")
        if not _DIGEST_IMAGE.fullmatch(image):
            raise ValueError("sandbox image must be pinned by sha256 digest")
        if timeout_seconds <= 0 or pids_limit <= 0:
            raise ValueError("timeout and pids limit must be positive")
        if not re.fullmatch(r"[1-9][0-9]*[kKmMgG]", memory_limit):
            raise ValueError("memory_limit must be a positive Docker memory quantity")
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", cpu_limit) or float(cpu_limit) <= 0:
            raise ValueError("cpu_limit must be a positive numeric quantity")
        self.image = image
        self.timeout_seconds = timeout_seconds
        self.memory_limit = memory_limit
        self.cpu_limit = cpu_limit
        self.pids_limit = pids_limit
        self.runner = runner or self._run

    @staticmethod
    def _run(command: Command, timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            list(command), capture_output=True, text=True, timeout=timeout,
            check=False, shell=False,
        )

    def build_command(self, argv: Command, container_name: str | None = None) -> list[str]:
        if not argv or any(not isinstance(part, str) or not part or "\\x00" in part for part in argv):
            raise ValueError("container command must be a non-empty argv sequence")
        name = container_name or f"aurora-job-{uuid4().hex}"
        return [
            "docker", "run", "--rm", "--init", "--name", name, "--network=none", "--read-only",
            "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
            "--pids-limit", str(self.pids_limit), "--memory", self.memory_limit,
            "--cpus", self.cpu_limit, "--user", "65532:65532",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
            "--mount", f"type=bind,src={self.workspace},dst=/workspace,rw",
            "--workdir", "/workspace", self.image, *argv,
        ]

    def execute(self, argv: Command) -> SandboxResult:
        container_name = f"aurora-job-{uuid4().hex}"
        command = self.build_command(argv, container_name)
        try:
            completed = self.runner(command, self.timeout_seconds)
            return SandboxResult(
                returncode=completed.returncode,
                stdout=(completed.stdout or "")[-20000:],
                stderr=(completed.stderr or "")[-20000:],
            )
        except subprocess.TimeoutExpired as exc:
            # The Docker CLI can time out while the daemon still owns the container.
            # Explicitly ask the daemon to terminate that uniquely named container.
            try:
                self.runner(["docker", "kill", container_name], min(10.0, self.timeout_seconds))
            except (OSError, subprocess.TimeoutExpired, ValueError):
                pass
            return SandboxResult(
                returncode=124,
                stdout=str(exc.stdout or "")[-20000:],
                stderr="sandbox execution timed out; termination requested",
                timed_out=True,
            )
        except OSError as exc:
            return SandboxResult(returncode=127, stdout="", stderr=f"sandbox unavailable: {exc}")


@dataclass(frozen=True)
class HumanApproval:
    artifact_digest: str
    action: str
    approver: str
    approved_at: datetime
    expires_at: datetime
    signature: str


def approval_payload(approval: HumanApproval) -> bytes:
    """Canonical bytes that the external approval-signing service must sign."""
    payload = {
        "artifact_digest": approval.artifact_digest,
        "action": approval.action,
        "approver": approval.approver,
        "approved_at": approval.approved_at.astimezone(timezone.utc).isoformat(),
        "expires_at": approval.expires_at.astimezone(timezone.utc).isoformat(),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


class HumanApprovalGate:
    """Require a trusted signature over an approval bound to digest and action."""

    def __init__(self, signature_verifier: Callable[[bytes, str], bool]) -> None:
        self.signature_verifier = signature_verifier

    def evaluate(
        self,
        artifact_digest: str,
        action: str,
        approval: HumanApproval | None,
        *,
        now: datetime | None = None,
    ) -> PromotionDecision:
        reasons: list[str] = []
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", artifact_digest):
            reasons.append("candidate artifact digest is invalid")
        if not action.strip():
            reasons.append("protected action is missing")
        if approval is None:
            reasons.append("human approval is missing")
        else:
            if approval.artifact_digest != artifact_digest:
                reasons.append("approval is bound to a different artifact")
            if approval.action != action:
                reasons.append("approval is for a different action")
            if not approval.approver.strip():
                reasons.append("approver identity is missing")
            current = now or datetime.now(timezone.utc)
            if current.tzinfo is None:
                reasons.append("evaluation time must be timezone-aware")
            if approval.approved_at.tzinfo is None or approval.expires_at.tzinfo is None:
                reasons.append("approval timestamps must be timezone-aware")
            elif not (approval.approved_at <= current < approval.expires_at):
                reasons.append("approval is not currently valid")
            if not approval.signature:
                reasons.append("approval signature is missing")
            else:
                try:
                    if not self.signature_verifier(approval_payload(approval), approval.signature):
                        reasons.append("approval signature is not trusted")
                except Exception:
                    reasons.append("approval signature verification failed")
        return PromotionDecision(
            allowed=not reasons, reasons=reasons, artifact_digest=artifact_digest
        )


def approval_fingerprint(approval: HumanApproval) -> str:
    """Return a stable fingerprint for audit correlation (not a signature)."""
    return "sha256:" + hashlib.sha256(approval_payload(approval)).hexdigest()
