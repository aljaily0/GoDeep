"""Server-side execution profiles. Commands, image and limits come ONLY from here: never from a model or a plan."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

PYTHON_UNITTEST_IMAGE = ("mirror.gcr.io/library/python@sha256:"
                         "7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34")


class ProfileUnavailable(LookupError):
    """The requested execution profile does not exist (stable error code ``execution_profile_unavailable``)."""
    code = "execution_profile_unavailable"


@dataclass(frozen=True)
class ExecutionProfile:
    id: str
    language: str
    versions: tuple[str, ...]
    image: str
    build_command: tuple[str, ...]
    test_command: tuple[str, ...]
    dependency_install: str = "none"
    network: str = "none"
    cpus: float = 1.0
    memory: str = "1g"
    pids: int = 128
    timeout_seconds: int = 300
    output_limit_chars: int = 20_000
    known_limitations: tuple[str, ...] = ()


PROFILES: dict[str, ExecutionProfile] = {
    "python-unittest": ExecutionProfile(
        id="python-unittest", language="python", versions=("3.12",), image=PYTHON_UNITTEST_IMAGE,
        build_command=("python", "-m", "compileall", "-q", "."),
        test_command=("python", "-m", "unittest", "discover", "-v"),
        dependency_install="none", network="none", cpus=1.0, memory="1g", pids=128, timeout_seconds=300,
        output_limit_chars=20_000,
        known_limitations=("No dependency installation (the sandbox has no network)",
                           "pytest projects are not supported",
                           "Tests must be discoverable by unittest discover from the repository root")),
}


def get_profile(profile_id: Any) -> ExecutionProfile:
    if not isinstance(profile_id, str) or profile_id not in PROFILES:
        raise ProfileUnavailable("execution profile is not available")
    return PROFILES[profile_id]


def profile_json(p: ExecutionProfile) -> dict:
    """Display form for the API (no secrets exist in a profile)."""
    return {"id": p.id, "language": p.language, "versions": list(p.versions), "image": p.image,
            "build_command": list(p.build_command), "test_command": list(p.test_command),
            "dependency_install": p.dependency_install, "network": p.network, "cpus": p.cpus, "memory": p.memory,
            "pids": p.pids, "timeout_seconds": p.timeout_seconds, "output_limit_chars": p.output_limit_chars,
            "known_limitations": list(p.known_limitations)}
