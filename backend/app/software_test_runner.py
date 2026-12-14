"""Run generated pytest files only inside a restrictive Docker container.

No local fallback is provided: if Docker or the pinned image is unavailable, fail closed.
Generated code is untrusted and must never be executed on the API/worker host.
"""
from __future__ import annotations
import argparse
import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_IMAGE = "python:3.12-slim"
MAX_TIMEOUT_SECONDS = 120


def run_tests(artifact_dir: Path, *, image: str = DEFAULT_IMAGE, timeout: int = 60) -> dict:
    artifact_dir = artifact_dir.expanduser().resolve(strict=True)
    generated = (artifact_dir / "generated").resolve(strict=True)
    src = generated / "src"
    tests = generated / "tests"
    if not src.is_dir() or not tests.is_dir():
        raise ValueError("Artifact directory must contain generated/src and generated/tests")
    if not any(tests.glob("test_*.py")):
        raise ValueError("No test_*.py files found")
    if not image or any(ch.isspace() for ch in image):
        raise ValueError("Invalid container image reference")
    timeout = max(5, min(int(timeout), MAX_TIMEOUT_SECONDS))
    docker = shutil.which("docker")
    if not docker:
        report = {
            "status": "blocked", "reason": "docker_not_installed", "tests_executed": False,
            "security_note": "Generated code was not executed because an isolated Docker runtime is required.",
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
        (artifact_dir / "test_result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report

    # The only mounted content is the generated source/test directory, read-only.
    # No network, host credentials, Docker socket, or writable host mount is exposed.
    command = [
        docker, "run", "--rm", "--pull=never", "--network=none", "--read-only",
        "--cap-drop=ALL", "--security-opt=no-new-privileges:true", "--pids-limit=64",
        "--memory=256m", "--cpus=1", "--user=65534:65534",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m",
        "--mount", f"type=bind,src={generated},dst=/input,readonly",
        "--workdir", "/tmp", image,
        "python", "-I", "-c",
        "import sys; sys.path.insert(0, '/input/src'); import pytest; raise SystemExit(pytest.main(['/input/tests', '-q', '-p', 'no:cacheprovider']))",
    ]
    started = datetime.now(timezone.utc).isoformat()
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
        status = "passed" if proc.returncode == 0 else "failed"
        report = {
            "status": status, "tests_executed": True, "return_code": proc.returncode,
            "stdout": proc.stdout[-12000:], "stderr": proc.stderr[-6000:],
            "container_image": image, "network_disabled": True, "read_only_root": True,
            "capabilities_dropped": True, "memory_limit_mb": 256, "cpu_limit": 1,
            "timeout_seconds": timeout, "started_at": started,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
    except subprocess.TimeoutExpired as exc:
        report = {
            "status": "timed_out", "tests_executed": True, "return_code": None,
            "stdout": (exc.stdout or "")[-12000:] if isinstance(exc.stdout, str) else "",
            "stderr": (exc.stderr or "")[-6000:] if isinstance(exc.stderr, str) else "",
            "container_image": image, "network_disabled": True, "read_only_root": True,
            "timeout_seconds": timeout, "started_at": started,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
    (artifact_dir / "test_result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Run generated Python tests inside a restricted Docker container only.")
    parser.add_argument("artifact_dir", help="Worker run artifact directory containing generated/")
    parser.add_argument("--image", default=DEFAULT_IMAGE, help="Locally available Docker image; never pulled automatically")
    parser.add_argument("--timeout", type=int, default=60, help="Test timeout in seconds (maximum 120)")
    args = parser.parse_args()
    try:
        report = run_tests(Path(args.artifact_dir), image=args.image, timeout=args.timeout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        report = {"status": "blocked", "tests_executed": False, "reason": str(exc)[:500]}
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "passed" else 1

if __name__ == "__main__":
    raise SystemExit(main())
