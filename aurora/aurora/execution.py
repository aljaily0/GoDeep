"""Restricted container execution and digest-bound human approval controls.

This module does not deploy artifacts or manage production credentials. The Docker
daemon and the configured image remain trusted infrastructure dependencies.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
from uuid import uuid4
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

from .contracts import PromotionDecision

Command = Sequence[str]
CommandRunner = Callable[[Command, float], subprocess.CompletedProcess[str]]
_DIGEST_IMAGE = re.compile(r"^[^\s@]+@sha256:[a-f0-9]{64}$")


# ---- explicit, enforced resource limits (host memory / disk) -----------------------------------------------------
MAX_OUTPUT_BYTES = 16 * 1024 * 1024         # hard cap on total container stdout+stderr read by the host; beyond it the container is killed
TAIL_BYTES_PER_STREAM = 64 * 1024           # only this much of each stream is ever held in memory (the tail)
RESULT_TAIL_CHARS = 20000                   # what a SandboxResult carries (callers store at most this)
WORKSPACE_GROWTH_LIMIT_BYTES = 256 * 1024 * 1024   # bytes a container may add to the bind-mounted workspace
WORKSPACE_GROWTH_LIMIT_ENTRIES = 20000      # files/directories a container may add to the workspace
FSIZE_ULIMIT_BYTES = 128 * 1024 * 1024      # per-file size limit inside the container (--ulimit fsize)


@dataclass(frozen=True)
class SandboxResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    truncated: bool = False         # output was cut (tail kept) because the stream exceeded the capture cap
    limit_exceeded: str = ""        # "" | "output" | "workspace": a hard limit was hit and the container was killed


class BoundedCompleted(subprocess.CompletedProcess):
    """CompletedProcess whose output was captured with a bounded buffer."""

    def __init__(self, args, returncode, stdout, stderr, *, truncated=False, limit_exceeded=""):
        super().__init__(args, returncode, stdout, stderr)
        self.truncated, self.limit_exceeded = truncated, limit_exceeded


def _container_name(command: Command) -> str | None:
    try:
        return str(command[list(command).index("--name") + 1])
    except (ValueError, IndexError):
        return None


def _kill_container(name: str | None) -> None:
    """Best effort: killing the ``docker run`` client does not stop the container; ask the daemon."""
    if not name:
        return
    for argv in (["docker", "kill", name], ["docker", "rm", "-f", name]):
        try:
            subprocess.run(argv, capture_output=True, timeout=15, check=False, shell=False)
        except (OSError, subprocess.SubprocessError):
            pass


def run_bounded(command: Command, timeout: float, *, max_output_bytes: int = MAX_OUTPUT_BYTES,
                tail_bytes: int = TAIL_BYTES_PER_STREAM) -> BoundedCompleted:
    """Run argv with stdout/stderr read in chunks into tail-only buffers (memory is bounded by ``2 * tail_bytes``
    regardless of output size). When the total output exceeds ``max_output_bytes`` the process (and, for ``docker run``,
    the named container) is killed and the result is marked ``limit_exceeded="output"``. Raises ``TimeoutExpired``
    (with the captured tail) on timeout, like ``subprocess.run``."""
    proc = subprocess.Popen(list(command), stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False)
    bufs = [bytearray(), bytearray()]
    state = {"total": 0, "cut": False}
    lock = threading.Lock()
    overflow = threading.Event()

    def pump(stream, idx: int) -> None:
        buf = bufs[idx]
        try:
            while True:
                chunk = stream.read1(65536)
                if not chunk:
                    return
                with lock:
                    state["total"] += len(chunk)
                    if state["total"] > max_output_bytes:
                        overflow.set()
                    buf += chunk
                    if len(buf) > 2 * tail_bytes:
                        del buf[:len(buf) - tail_bytes]
                        state["cut"] = True
                if overflow.is_set():
                    return                       # stop reading; the supervisor kills the process
        except (OSError, ValueError):
            return

    readers = [threading.Thread(target=pump, args=(proc.stdout, 0), daemon=True),
               threading.Thread(target=pump, args=(proc.stderr, 1), daemon=True)]
    for r in readers:
        r.start()

    def snapshot() -> tuple[str, str]:
        with lock:
            out = [bytes(b[-tail_bytes:]).decode("utf-8", "replace") for b in bufs]
        return out[0], out[1]

    deadline = time.monotonic() + timeout
    try:
        while True:
            if overflow.is_set():
                break
            try:
                proc.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                pass
            if time.monotonic() >= deadline:
                proc.kill()
                for r in readers:
                    r.join(5)
                raise subprocess.TimeoutExpired(list(command), timeout, output=snapshot()[0].encode("utf-8"))
        exceeded = overflow.is_set()
        if exceeded:
            proc.kill()
            _kill_container(_container_name(command))
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        for r in readers:
            r.join(5)
    finally:
        for f in (proc.stdout, proc.stderr):
            try:
                f.close()
            except OSError:
                pass
    out, err = snapshot()
    rc = proc.returncode if proc.returncode is not None else -9
    if exceeded and rc == 0:
        rc = 137
    return BoundedCompleted(list(command), rc, out, err, truncated=state["cut"] or exceeded,
                            limit_exceeded="output" if exceeded else "")


def _tree_usage(root: Path, byte_cap: int, entry_cap: int) -> tuple[int, int]:
    """(bytes, entries) under root, not following symlinks; stops early once either cap is passed."""
    total = entries = 0
    stack = [str(root)]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    entries += 1
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
                    if total > byte_cap or entries > entry_cap:
                        return total, entries
        except OSError:
            pass
    return total, entries


class _WorkspaceGuard:
    """Polls the bind-mounted workspace while a container runs and calls ``on_exceed`` once the container has added more
    than the allowed bytes/entries (a bind mount cannot carry a quota)."""

    def __init__(self, root: Path, max_bytes: int, max_entries: int, on_exceed: Callable[[], None],
                 interval: float = 0.5) -> None:
        self.root, self.max_bytes, self.max_entries = root, max_bytes, max_entries
        self.on_exceed, self.interval = on_exceed, interval
        self.exceeded = False
        self._stop = threading.Event()
        self._base = _tree_usage(root, 1 << 62, 1 << 62)
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        bb, be = self._base
        while not self._stop.wait(self.interval):
            b, e = _tree_usage(self.root, bb + self.max_bytes, be + self.max_entries)
            if b - bb > self.max_bytes or e - be > self.max_entries:
                self.exceeded = True
                try:
                    self.on_exceed()
                finally:
                    return  # noqa: B012 - the watchdog thread ends here even if the callback fails

    def __enter__(self) -> "_WorkspaceGuard":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(5)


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
        workspace_read_only: bool = False,
        runner: CommandRunner | None = None,
        max_output_bytes: int = MAX_OUTPUT_BYTES,
        workspace_growth_limit_bytes: int | None = WORKSPACE_GROWTH_LIMIT_BYTES,
        workspace_growth_limit_entries: int = WORKSPACE_GROWTH_LIMIT_ENTRIES,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        if not self.workspace.is_dir():
            raise ValueError("workspace must be an existing directory")
        if "," in str(self.workspace) or "\x00" in str(self.workspace):
            # the path is placed in a comma-separated --mount option: a comma would inject further options
            raise ValueError("workspace path must not contain a comma")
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
        self.workspace_read_only = bool(workspace_read_only)
        self.max_output_bytes = int(max_output_bytes)
        self.workspace_growth_limit_bytes = workspace_growth_limit_bytes
        self.workspace_growth_limit_entries = int(workspace_growth_limit_entries)
        self.runner = runner or (lambda c, t: run_bounded(c, t, max_output_bytes=self.max_output_bytes))
        self.cleanup_attempts = 6
        self.cleanup_backoff_seconds = 2.0
        self.sleep = time.sleep

    @staticmethod
    def _run(command: Command, timeout: float) -> subprocess.CompletedProcess[str]:
        return run_bounded(command, timeout)         # bounded buffers; never subprocess.run(capture_output=True)

    def build_command(self, argv: Command, container_name: str | None = None) -> list[str]:
        if not argv or any(not isinstance(part, str) or not part or "\x00" in part for part in argv):
            raise ValueError("container command must be a non-empty argv sequence")
        name = container_name or f"aurora-job-{uuid4().hex}"
        return [
            "docker", "run", "--rm", "--init", "--name", name, "--network=none", "--read-only",
            "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
            "--pull=never",                          # never fetch: only the locally verified pinned image runs
            "--pids-limit", str(self.pids_limit), "--memory", self.memory_limit,
            "--memory-swap", self.memory_limit,      # no swap beyond the memory limit
            "--cpus", self.cpu_limit, "--user", "65532:65532",
            "--ulimit", f"fsize={FSIZE_ULIMIT_BYTES}:{FSIZE_ULIMIT_BYTES}",   # no single file larger than this
            "--log-driver=none",                     # the daemon stores no copy of the output (the CLI streams it; we cap it)
            "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "HOME=/tmp",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
            "--mount", f"type=bind,src={self.workspace},dst=/workspace"
                       + (",readonly" if self.workspace_read_only else ""),
            "--workdir", "/workspace", self.image, *argv,
        ]

    def execute(self, argv: Command) -> SandboxResult:
        container_name = f"aurora-job-{uuid4().hex}"
        return self._run_guarded(self.build_command(argv, container_name), container_name)

    def _result_from(self, completed: subprocess.CompletedProcess) -> SandboxResult:
        out, err = completed.stdout or "", completed.stderr or ""
        return SandboxResult(
            returncode=completed.returncode, stdout=out[-RESULT_TAIL_CHARS:], stderr=err[-RESULT_TAIL_CHARS:],
            truncated=bool(getattr(completed, "truncated", False)) or len(out) > RESULT_TAIL_CHARS
            or len(err) > RESULT_TAIL_CHARS,
            limit_exceeded=str(getattr(completed, "limit_exceeded", "") or ""))

    def _run_guarded(self, command: list[str], container_name: str) -> SandboxResult:
        guard = None
        if self.workspace_growth_limit_bytes is not None and not self.workspace_read_only:
            guard = _WorkspaceGuard(
                self.workspace, int(self.workspace_growth_limit_bytes), self.workspace_growth_limit_entries,
                lambda: self._kill_now(container_name))
        try:
            if guard is not None:
                guard.__enter__()
            try:
                completed = self.runner(command, self.timeout_seconds)
                result = self._result_from(completed)
                if guard is not None and guard.exceeded:
                    result = SandboxResult(
                        137 if result.returncode == 0 else result.returncode, result.stdout,
                        (result.stderr + "\n" if result.stderr else "")
                        + "sandbox workspace growth limit exceeded; container killed",
                        truncated=result.truncated, limit_exceeded="workspace")
                elif result.limit_exceeded == "output":
                    result = SandboxResult(
                        result.returncode, result.stdout,
                        (result.stderr + "\n" if result.stderr else "")
                        + "sandbox output limit exceeded; container killed",
                        truncated=True, limit_exceeded="output")
                return result
            finally:
                if guard is not None:
                    guard.__exit__(None, None, None)
        except subprocess.TimeoutExpired as exc:
            # The Docker CLI can time out while the daemon still owns the container.
            # Explicitly ask the daemon to terminate that uniquely named container.
            self._kill_now(container_name)
            removed = self._remove_until_gone(container_name)
            return SandboxResult(
                returncode=124,
                stdout=(exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes)
                        else str(exc.stdout or ""))[-RESULT_TAIL_CHARS:],
                stderr="sandbox execution timed out; termination requested"
                       + ("" if removed else "; container removal NOT confirmed: " + container_name),
                timed_out=True,
            )
        except OSError as exc:
            return SandboxResult(returncode=127, stdout="", stderr=f"sandbox unavailable: {exc}")

    def _kill_now(self, container_name: str) -> None:
        try:
            self.runner(["docker", "kill", container_name], min(10.0, self.timeout_seconds))
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass

    def _remove_until_gone(self, container_name: str) -> bool:
        """Force-remove the container and confirm it is gone.

        When the CLI times out before the daemon has finished creating the container,
        a single ``rm -f`` can run before the container exists and the daemon then
        creates it anyway (left in state ``Created``). Retry, bounded, until
        ``docker inspect`` no longer finds it.
        """
        for attempt in range(self.cleanup_attempts):
            try:
                self.runner(["docker", "rm", "-f", container_name], 10.0)
                probe = self.runner(
                    ["docker", "inspect", "--format", "{{.Id}}", container_name], 10.0)
                if probe.returncode != 0:
                    return True
            except (OSError, subprocess.TimeoutExpired, ValueError):
                pass
            if attempt + 1 < self.cleanup_attempts:
                self.sleep(self.cleanup_backoff_seconds)
        return False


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
