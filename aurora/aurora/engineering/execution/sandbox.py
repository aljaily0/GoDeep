"""Docker sandbox wiring for execution profiles: container names/labels carry the execution id (so the host can kill them
on cancellation), cooperative cancellation while a container runs, and a recorder of every run. Built on
``execution.DockerSandboxRunner`` (pinned image, no network, read-only root, caps dropped, non-root, limits)."""
from __future__ import annotations

import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence
from uuid import uuid4

from aurora.execution import CommandRunner, DockerSandboxRunner, SandboxResult

from .profiles import ExecutionProfile

CancelCheck = Callable[[], bool]
LABEL_EXECUTION = "aurora.execution"
LABEL_ROLE = "aurora.role"
NAME_PREFIX = "aurora-job-"
_NOT_ID = re.compile(r"[^a-z0-9]+")


class ExecutionCancelled(Exception):
    """The cancel check fired; stop before the next step (stable code ``cancelled``)."""
    code = "cancelled"


def safe_token(value: object, limit: int = 40) -> str:
    s = _NOT_ID.sub("-", str(value).lower()).strip("-")[:limit].strip("-")
    return s or "x"


def container_prefix(execution_id: object, role: str) -> str:
    return f"{NAME_PREFIX}{safe_token(execution_id)}-{safe_token(role, 16)}-"


@dataclass(frozen=True)
class RunRecord:
    role: str
    container: str
    argv: tuple[str, ...]
    returncode: int
    timed_out: bool
    cancelled: bool
    output: str                 # raw stdout+stderr (NOT yet redacted): callers must redact before storing
    seconds: float
    truncated: bool = False     # output was cut (capture cap / tail kept)
    limit_exceeded: str = ""    # "" | "output" | "workspace": a hard limit killed the container


def _docker_runner(docker: str, inner: CommandRunner | None) -> CommandRunner:
    base = inner or DockerSandboxRunner._run

    def run(command: Sequence[str], timeout: float) -> "subprocess.CompletedProcess[str]":
        cmd = list(command)
        if cmd and cmd[0] == "docker":
            cmd[0] = docker
        return base(cmd, timeout)
    return run


class _NamedSandbox(DockerSandboxRunner):
    def __init__(self, workspace: Path, *, image: str, name: str, labels: dict[str, str],
                 cancel_check: CancelCheck | None, poll_seconds: float = 0.25, **kw) -> None:
        super().__init__(workspace, image=image, **kw)
        self._name, self._labels, self._cancel, self._poll = name, labels, cancel_check, poll_seconds
        self.cancelled = False

    def build_command(self, argv, container_name=None):                 # type: ignore[override]
        cmd = super().build_command(argv, container_name or self._name)
        at = cmd.index("--name")
        extra: list[str] = []
        for k, v in sorted(self._labels.items()):
            extra += ["--label", f"{k}={v}"]
        cmd[at:at] = extra
        return cmd

    def _guarded(self, command: list[str]) -> SandboxResult:
        # bounded output capture, workspace growth guard, timeout kill: shared with DockerSandboxRunner
        return self._run_guarded(command, self._name)

    def execute(self, argv):                                             # type: ignore[override]
        command = self.build_command(argv, self._name)
        if self._cancel is None:
            return self._guarded(command)
        box: dict[str, SandboxResult] = {}
        th = threading.Thread(target=lambda: box.__setitem__("r", self._guarded(command)), daemon=True)
        th.start()
        while th.is_alive():
            th.join(self._poll)
            if th.is_alive() and self._cancel():
                self.cancelled = True
                try:
                    self.runner(["docker", "kill", self._name], 10.0)
                except (OSError, subprocess.TimeoutExpired, ValueError):
                    pass
                self._remove_until_gone(self._name)
                th.join(15)
                return SandboxResult(137, "", "sandbox execution cancelled")
        return box["r"]


class ProfileSandbox:
    """``swe_verifiers.TestRunner`` for one execution role (``build``, ``test``, ``verify-build``, ``verify-test``).
    Every ``run`` starts a NEW container ``aurora-job-<execution>-<role>-<random>`` labelled with the execution id."""
    __test__ = False
    isolation = "container"

    def __init__(self, profile: ExecutionProfile, execution_id: object, role: str, *,
                 cancel_check: CancelCheck | None = None, command_runner: CommandRunner | None = None,
                 docker: str = "docker", poll_seconds: float = 0.25) -> None:
        self.profile, self.execution_id, self.role = profile, execution_id, role
        self._cancel, self._poll = cancel_check, poll_seconds
        self._runner = _docker_runner(docker, command_runner)
        self.records: list[RunRecord] = []

    def run(self, workdir: Path, argv: Sequence[str], timeout_seconds: float) -> SandboxResult:
        p = self.profile
        name = container_prefix(self.execution_id, self.role) + uuid4().hex[:12]
        box = _NamedSandbox(
            Path(workdir), image=p.image, name=name,
            labels={LABEL_EXECUTION: safe_token(self.execution_id), LABEL_ROLE: safe_token(self.role, 16)},
            cancel_check=self._cancel, poll_seconds=self._poll, timeout_seconds=min(timeout_seconds, p.timeout_seconds),
            memory_limit=p.memory, cpu_limit=f"{p.cpus:g}", pids_limit=p.pids, runner=self._runner)
        t0 = time.monotonic()
        res = box.execute(list(argv))
        out = res.stdout + (("\n" + res.stderr) if res.stderr else "")
        self.records.append(RunRecord(self.role, name, tuple(argv), res.returncode, res.timed_out, box.cancelled,
                                      out[-p.output_limit_chars:], round(time.monotonic() - t0, 3),
                                      res.truncated or len(out) > p.output_limit_chars, res.limit_exceeded))
        return res

    @property
    def cancelled(self) -> bool:
        return any(r.cancelled for r in self.records)

    @property
    def containers(self) -> tuple[str, ...]:
        return tuple(r.container for r in self.records)


class UnavailableSandbox:
    """Used when Docker (or the pinned image) is not available: never runs anything, reports exit 127."""
    __test__ = False
    isolation = "container"

    def __init__(self, reason: str = "docker unavailable") -> None:
        self.reason, self.records = reason, []

    def run(self, workdir, argv, timeout_seconds) -> SandboxResult:
        return SandboxResult(127, "", f"sandbox unavailable: {self.reason}")

    cancelled = False
    containers: tuple[str, ...] = ()


def docker_probe(image: str, *, docker: str = "docker", command_runner: CommandRunner | None = None,
                 timeout: float = 30.0) -> tuple[bool, str]:
    """(available, reason): the docker CLI answers AND the pinned image is present locally (no pulls ever)."""
    run = _docker_runner(docker, command_runner)
    try:
        r = run(["docker", "image", "inspect", "--format", "{{.Id}}", image], timeout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return False, f"docker unavailable: {type(exc).__name__}"
    if r.returncode != 0:
        return False, "docker daemon unreachable or sandbox image not present locally"
    return True, ""


def kill_execution_containers(execution_id: object, *, docker: str = "docker",
                              command_runner: CommandRunner | None = None) -> list[str]:
    """Force-remove every ``aurora-job-*`` container labelled with this execution (host-side cancellation).
    Returns the names removed. Never touches containers that are not named ``aurora-job-*``."""
    run = _docker_runner(docker, command_runner)
    try:
        r = run(["docker", "ps", "-a", "--filter", f"label={LABEL_EXECUTION}={safe_token(execution_id)}",
                 "--format", "{{.Names}}"], 30.0)
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    names = [n.strip() for n in (r.stdout or "").splitlines() if n.strip().startswith(NAME_PREFIX)]
    removed = []
    for n in names:
        try:
            run(["docker", "rm", "-f", n], 30.0)
            removed.append(n)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return removed
