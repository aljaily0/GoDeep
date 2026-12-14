"""Independent, fail-closed verification pipeline for AURORA artifacts.

The verifier is intentionally separate from agent execution. It runs local tools,
checks artifact integrity and policy shape, and never deploys or signs artifacts.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import shlex
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

from .contracts import VerificationEvidence, VerificationStatus
from .verification import DeploymentGate

Command = Sequence[str]
CommandRunner = Callable[[Command, float], subprocess.CompletedProcess[str]]


def artifact_digest(path: str | Path) -> str:
    """Hash a file or directory deterministically, including relative file names."""
    target = Path(path).resolve()
    if not target.exists():
        raise FileNotFoundError(target)
    digest = hashlib.sha256()
    excluded = {".git", ".pytest_cache", "__pycache__", ".mypy_cache", ".ruff_cache", "node_modules", ".venv", "venv"}
    files = [target] if target.is_file() else sorted(
        p for p in target.rglob("*")
        if p.is_file() and not any(part in excluded for part in p.relative_to(target).parts)
    )
    for file_path in files:
        relative = file_path.name if target.is_file() else file_path.relative_to(target).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        with file_path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        digest.update(b"\0")
    return f"sha256:{digest.hexdigest()}"


class AuditLog:
    """Append-only hash-chained JSONL audit log (tampering is detectable)."""
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def append(self, record: dict) -> dict:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        previous = "0" * 64
        if self.path.exists():
            lines = [line for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip()]
            if lines:
                previous = json.loads(lines[-1])["record_hash"]
        payload = {"previous_hash": previous, **record}
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        payload["record_hash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, sort_keys=True) + "\n")
        return payload

    def verify_chain(self) -> bool:
        if not self.path.exists():
            return True
        previous = "0" * 64
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            claimed = record.pop("record_hash", None)
            if record.get("previous_hash") != previous:
                return False
            canonical = json.dumps(record, sort_keys=True, separators=(",", ":"))
            actual = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            if claimed != actual:
                return False
            previous = claimed
        return True


class TVCPVerifier:
    """Runs independent checks. Missing tools, timeouts, and errors all fail closed."""
    def __init__(
        self,
        artifact_path: str | Path,
        *,
        timeout_seconds: float = 300,
        signature_command: Command | None = None,
        command_overrides: dict[str, Command] | None = None,
        command_runner: CommandRunner | None = None,
        audit_log: AuditLog | None = None,
    ) -> None:
        self.artifact_path = Path(artifact_path).resolve()
        self.timeout_seconds = timeout_seconds
        self.signature_command = list(signature_command) if signature_command else None
        self.command_overrides = command_overrides or {}
        self.command_runner = command_runner or self._run
        self.audit_log = audit_log

    def _run(self, command: Command, timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.run(list(command), cwd=self.artifact_path, capture_output=True, text=True,
                              timeout=timeout, check=False)

    def _command_check(self, name: str, default: Command) -> bool:
        command = self.command_overrides.get(name, default)
        try:
            result = self.command_runner(command, self.timeout_seconds)
            return result.returncode == 0
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return False

    def _architecture_policy_check(self) -> bool:
        policy_path = self.artifact_path / "policies" / "deployment-gate.json"
        try:
            policy = json.loads(policy_path.read_text(encoding="utf-8"))
            return (
                policy.get("default") == "deny"
                and set(DeploymentGate.REQUIRED_CHECKS).issubset(set(policy.get("required_checks", [])))
                and policy.get("require_signature_verification") is True
            )
        except (OSError, ValueError, TypeError):
            return False

    def verify_artifact(self) -> VerificationEvidence:
        digest = artifact_digest(self.artifact_path)
        checks = {
            "static_analysis": self._command_check("static_analysis", ["ruff", "check", "."]),
            "tests": self._command_check("tests", ["python", "-m", "pytest", "-q"]),
            "dependency_scan": self._command_check("dependency_scan", ["pip-audit"]),
            "security_scan": self._command_check("security_scan", ["semgrep", "scan", "--config", "auto", "."]),
            "architecture_policy": self._architecture_policy_check(),
            "artifact_integrity": artifact_digest(self.artifact_path) == digest,
        }
        signature_verified = False
        if self.signature_command:
            try:
                result = self.command_runner([*self.signature_command, str(self.artifact_path)], self.timeout_seconds)
                signature_verified = result.returncode == 0
            except (OSError, subprocess.TimeoutExpired, ValueError):
                signature_verified = False
        passed = all(checks.values()) and signature_verified
        evidence = VerificationEvidence(
            artifact_digest=digest,
            status=VerificationStatus.PASSED if passed else VerificationStatus.FAILED,
            checks=checks,
            verifier_id="aurora-tvcp-local-1",
            verified_at=datetime.now(timezone.utc),
            signature_verified=signature_verified,
        )
        decision = DeploymentGate().evaluate(digest, evidence)
        if self.audit_log:
            self.audit_log.append({
                "event": "verification_completed",
                "artifact_digest": digest,
                "status": evidence.status.value,
                "checks": checks,
                "signature_verified": signature_verified,
                "promotion_allowed": decision.allowed,
                "reasons": decision.reasons,
                "verified_at": evidence.verified_at.isoformat(),
            })
        return evidence

    async def verify(self, artifact_digest_value: str) -> VerificationEvidence:
        evidence = await asyncio.to_thread(self.verify_artifact)
        if evidence.artifact_digest != artifact_digest_value:
            evidence.status = VerificationStatus.FAILED
        return evidence


def parse_signature_command(value: str | None) -> list[str] | None:
    """Parse a trusted operator-supplied verifier command without invoking a shell."""
    return shlex.split(value) if value and value.strip() else None
