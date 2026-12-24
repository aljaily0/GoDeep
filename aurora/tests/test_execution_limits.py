"""Hardening: explicit, enforced limits on sandbox output / workspace growth / logs (host memory and disk).

Unit tests use plain host child processes and fake runners. The ``docker`` tests (opt-in, AURORA_RUN_DOCKER_TESTS=1)
use the locally present digest-pinned image and never pull.
"""
import os
import shutil
import subprocess
import sys
import time

import pytest

from aurora.execution import (
    BoundedCompleted,
    DockerSandboxRunner,
    SandboxResult,
    run_bounded,
)

FAKE_IMAGE = "registry.example/aurora-runner@sha256:" + "a" * 64
IMAGE = os.environ.get(
    "AURORA_TEST_DOCKER_IMAGE",
    "mirror.gcr.io/library/python@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34")


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


# ------------------------------------------------------------------------------ bounded stream buffer (fake process)
def test_run_bounded_keeps_only_the_tail_and_marks_truncated():
    code = "import sys\nfor i in range(20000): sys.stdout.write('line%06d\\n' % i)\n"
    r = run_bounded(_py(code), 60, max_output_bytes=10 * 1024 * 1024, tail_bytes=4096)
    assert r.returncode == 0 and r.truncated and r.limit_exceeded == ""
    assert len(r.stdout.encode()) <= 4096
    assert r.stdout.rstrip().endswith("line019999") and "line000000" not in r.stdout


def test_run_bounded_small_output_is_complete_and_not_truncated():
    r = run_bounded(_py("print('hello'); import sys; print('err', file=sys.stderr)"), 60)
    assert r.returncode == 0 and r.stdout.strip() == "hello" and r.stderr.strip() == "err"
    assert not r.truncated and r.limit_exceeded == ""


def test_run_bounded_kills_a_flood_promptly_and_keeps_memory_bounded():
    code = "import sys\nb='x'*65536\nwhile True: sys.stdout.write(b)\n"
    t0 = time.monotonic()
    r = run_bounded(_py(code), 120, max_output_bytes=2 * 1024 * 1024, tail_bytes=8192)
    assert time.monotonic() - t0 < 30
    assert r.limit_exceeded == "output" and r.truncated and r.returncode != 0
    assert len(r.stdout.encode()) <= 8192


def test_run_bounded_stderr_flood_counts_towards_the_same_cap():
    code = "import sys\nb='e'*65536\nwhile True: sys.stderr.write(b)\n"
    r = run_bounded(_py(code), 120, max_output_bytes=1024 * 1024, tail_bytes=8192)
    assert r.limit_exceeded == "output" and len(r.stderr.encode()) <= 8192


def test_run_bounded_timeout_raises_with_captured_tail():
    code = "import sys,time\nprint('started', flush=True)\ntime.sleep(60)\n"
    with pytest.raises(subprocess.TimeoutExpired) as ei:
        run_bounded(_py(code), 2)
    assert b"started" in (ei.value.stdout or b"")


# ------------------------------------------------------------------------------ DockerSandboxRunner with a fake runner
def test_command_has_log_driver_none_and_fsize_ulimit_and_size_limited_tmpfs(tmp_path):
    cmd = DockerSandboxRunner(tmp_path, image=FAKE_IMAGE).build_command(["python", "-c", "pass"])
    assert "--log-driver=none" in cmd
    i = cmd.index("--ulimit")
    assert cmd[i + 1].startswith("fsize=")
    assert any(c.startswith("/tmp:") and "size=64m" in c for c in cmd)
    assert "--read-only" in cmd and "--rm" in cmd


def test_output_limit_result_is_marked_denied_and_truncated(tmp_path):
    def runner(command, timeout):
        return BoundedCompleted(command, 137, "tail-out", "tail-err", truncated=True, limit_exceeded="output")
    res = DockerSandboxRunner(tmp_path, image=FAKE_IMAGE, runner=runner).execute(["python", "-c", "pass"])
    assert res.limit_exceeded == "output" and res.truncated and res.returncode == 137
    assert "output limit exceeded" in res.stderr and res.stdout == "tail-out"


def test_oversized_plain_completed_output_is_capped_to_result_tail(tmp_path):
    def runner(command, timeout):
        return subprocess.CompletedProcess(command, 0, "o" * 50000, "e" * 50000)
    res = DockerSandboxRunner(tmp_path, image=FAKE_IMAGE, runner=runner).execute(["python", "-c", "pass"])
    assert len(res.stdout) == 20000 and len(res.stderr) == 20000 and res.truncated


def test_workspace_growth_guard_kills_the_container_and_marks_workspace(tmp_path):
    calls = []

    def runner(command, timeout):
        calls.append(list(command))
        if command[:2] == ["docker", "run"]:
            (tmp_path / "big.bin").write_bytes(b"\0" * (3 * 1024 * 1024))
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not any(c[:2] == ["docker", "kill"] for c in calls):
                time.sleep(0.05)
            return subprocess.CompletedProcess(command, 0, "", "")
        return subprocess.CompletedProcess(command, 0, "", "")
    sb = DockerSandboxRunner(tmp_path, image=FAKE_IMAGE, runner=runner, workspace_growth_limit_bytes=1024 * 1024)
    res = sb.execute(["python", "-c", "pass"])
    assert res.limit_exceeded == "workspace" and res.returncode == 137
    assert "growth limit exceeded" in res.stderr
    kills = [c for c in calls if c[:2] == ["docker", "kill"]]
    assert kills and kills[0][2].startswith("aurora-job-")


def test_workspace_growth_guard_entry_limit(tmp_path):
    calls = []

    def runner(command, timeout):
        calls.append(list(command))
        if command[:2] == ["docker", "run"]:
            for i in range(50):
                (tmp_path / f"f{i}").write_bytes(b"x")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not any(c[:2] == ["docker", "kill"] for c in calls):
                time.sleep(0.05)
        return subprocess.CompletedProcess(command, 0, "", "")
    sb = DockerSandboxRunner(tmp_path, image=FAKE_IMAGE, runner=runner, workspace_growth_limit_entries=10)
    assert sb.execute(["python", "-c", "pass"]).limit_exceeded == "workspace"


def test_workspace_growth_within_limit_is_not_denied(tmp_path):
    def runner(command, timeout):
        if command[:2] == ["docker", "run"]:
            (tmp_path / "small.txt").write_text("ok")
            time.sleep(1.2)
        return subprocess.CompletedProcess(command, 0, "fine", "")
    res = DockerSandboxRunner(tmp_path, image=FAKE_IMAGE, runner=runner).execute(["python", "-c", "pass"])
    assert res.returncode == 0 and res.limit_exceeded == "" and not res.truncated


def test_preexisting_workspace_content_does_not_count_as_growth(tmp_path):
    (tmp_path / "existing.bin").write_bytes(b"\0" * (3 * 1024 * 1024))

    def runner(command, timeout):
        time.sleep(1.2)
        return subprocess.CompletedProcess(command, 0, "", "")
    sb = DockerSandboxRunner(tmp_path, image=FAKE_IMAGE, runner=runner, workspace_growth_limit_bytes=1024 * 1024)
    assert sb.execute(["python", "-c", "pass"]).limit_exceeded == ""


# ------------------------------------------------------------------------------ real Docker (opt-in)
def _docker_ready() -> bool:
    if os.environ.get("AURORA_RUN_DOCKER_TESTS") != "1" or not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


docker = pytest.mark.skipif(not _docker_ready(), reason="set AURORA_RUN_DOCKER_TESTS=1 (pinned image must be local)")


def _names(prefix_ids):
    out = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}", "--filter", "name=aurora-job-"],
                         capture_output=True, text=True, timeout=30).stdout.split()
    return [n for n in out if n in prefix_ids]


def _spy(names):
    def runner(cmd, timeout):
        if cmd[:2] == ["docker", "run"]:
            names.append(cmd[cmd.index("--name") + 1])
        return DockerSandboxRunner._run(cmd, timeout)
    return runner


@docker
def test_container_printing_hundreds_of_megabytes_is_bounded_killed_and_removed(tmp_path):
    names = []
    def runner(c, t):
        if c[:2] == ["docker", "run"]:
            names.append(c[c.index("--name") + 1])
        return run_bounded(c, t, max_output_bytes=8 * 1024 * 1024)
    sb = DockerSandboxRunner(tmp_path, image=IMAGE, timeout_seconds=300, runner=runner)
    t0 = time.monotonic()
    r = sb.execute(["python", "-c",
                    "import sys\nb=('y'*1023+'\\n')*1024\nfor _ in range(200): sys.stdout.write(b)\n"
                    "sys.stdout.flush()\nimport time; time.sleep(900)"])
    took = time.monotonic() - t0
    assert r.limit_exceeded == "output" and r.truncated and r.returncode != 0
    assert len(r.stdout) <= 20000 and len(r.stderr) <= 20100
    assert not r.timed_out and took < 280, took  # killed by the output cap, not by the 300 s timeout (container start-up on this host can take ~1 min)
    time.sleep(3)
    assert names and not _names(set(names))     # the container was removed (kill + --rm)


@docker
def test_container_writing_files_to_the_workspace_is_stopped_by_the_growth_guard(tmp_path):
    names = []
    w = tmp_path / "w"
    w.mkdir()
    sb = DockerSandboxRunner(w, image=IMAGE, timeout_seconds=120, runner=_spy(names),
                             workspace_growth_limit_bytes=24 * 1024 * 1024)
    code = ("import os,time\nfor i in range(400):\n"
            " open('/workspace/f%d.bin'%i,'wb').write(b'\\0'*(4*1024*1024))\n time.sleep(0.05)\n")
    t0 = time.monotonic()
    r = sb.execute(["python", "-c", code])
    assert r.limit_exceeded == "workspace" and r.returncode == 137, (r.returncode, r.stderr)
    assert not r.timed_out and time.monotonic() - t0 < 280
    used = sum(f.stat().st_size for f in w.iterdir())
    assert used < 24 * 1024 * 1024 + 20 * 4 * 1024 * 1024       # stopped long before the 1.6 GB it tried to write
    time.sleep(3)
    assert not _names(set(names))


@docker
def test_single_huge_file_is_refused_by_the_fsize_ulimit_and_tmpfs_is_size_limited(tmp_path):
    w = tmp_path / "w"
    w.mkdir()
    sb = DockerSandboxRunner(w, image=IMAGE, timeout_seconds=400, workspace_growth_limit_bytes=None)
    code = ("import sys\nf=open('/workspace/one.bin','wb')\n"
            "try:\n  for _ in range(300): f.write(b'\\0'*(1024*1024)); f.flush()\n"
            "except OSError as e: print('EFBIG' if e.errno==27 else e); sys.exit(3)\n")
    r = sb.execute(["python", "-c", code])
    assert r.returncode in (3, 153, 137), (r.returncode, r.stdout, r.stderr)
    assert (w / "one.bin").stat().st_size <= 128 * 1024 * 1024
    code = ("import sys\ntry:\n  open('/tmp/t.bin','wb').write(b'\\0'*(100*1024*1024))\n"
            "except OSError as e: print('ENOSPC' if e.errno==28 else e); sys.exit(3)\n")
    r = sb.execute(["python", "-c", code])
    assert r.returncode == 3 and "ENOSPC" in r.stdout, (r.returncode, r.stdout, r.stderr)


@docker
def test_output_is_streamed_and_the_daemon_stores_no_log_copy(tmp_path):
    names = []
    sb = DockerSandboxRunner(tmp_path, image=IMAGE, timeout_seconds=60, runner=_spy(names))
    sb.execute(["python", "-c", "print('hello-log')"])
    r = sb.execute(["python", "-c", "print('hello-stream')"])
    assert "hello-stream" in r.stdout and r.returncode == 0     # attach streaming works with --log-driver=none
    # the container (--rm) is gone, so no daemon-side log remains; verify the flag is what we ship
    assert "--log-driver=none" in sb.build_command(["true"])
    assert not _names(set(names))

