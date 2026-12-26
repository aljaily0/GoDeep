"""The engine's deadline is enforceable: on timeout the WHOLE process tree is terminated, every wait is bounded, and the
timeout plus its cleanup are recorded. Regression for a hung PostgreSQL run (cmd -> bash -> pytest) that outlived its
1800 s deadline because only the direct child was killed while a grandchild kept the output pipe open."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from evidence import runner

# parent spawns a grandchild that INHERITS stdout (keeps the pipe open), records its pid, then both sleep
_TREE = r"""
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; print('grandchild up', flush=True); time.sleep(300)"])
open(sys.argv[1], "w").write(str(child.pid))
print("parent up", flush=True)
time.sleep(300)
"""


def _alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:                                                   # a zombie awaiting reaping by init counts as gone
        return Path(f"/proc/{pid}/status").read_text().find("State:\tZ") < 0
    except OSError:
        return True


def _wait_pid_file(path: Path, limit: float = 60) -> int:
    end = time.time() + limit
    while time.time() < end:
        if path.is_file() and path.read_text().strip():
            return int(path.read_text())
        time.sleep(0.2)
    raise AssertionError("the grandchild never started")


def test_a_timeout_terminates_the_whole_tree_and_returns_in_bounded_time(tmp_path):
    pid_file = tmp_path / "grandchild.pid"
    t0 = time.time()
    rc, out, timed_out, note = runner.execute([sys.executable, "-c", _TREE, str(pid_file)], tmp_path, dict(os.environ), 8)
    elapsed = time.time() - t0
    grandchild = _wait_pid_file(pid_file, 5)
    assert timed_out and rc is None
    assert elapsed < 120, elapsed                                     # never waits for the 300 s sleepers
    assert "terminated" in note, note                                 # the cleanup is reported
    assert "parent up" in out                                         # output captured before the deadline is kept
    end = time.time() + 30
    while _alive(grandchild) and time.time() < end:
        time.sleep(0.5)
    assert not _alive(grandchild), "an orphaned grandchild survived the deadline"


def test_a_normal_run_is_unchanged(tmp_path):
    rc, out, timed_out, note = runner.execute([sys.executable, "-c", "print('ok'); raise SystemExit(3)"], tmp_path,
                                              dict(os.environ), 60)
    assert (rc, timed_out, note) == (3, False, "") and out.strip() == "ok"


def test_run_plan_records_the_timeout_and_its_cleanup_never_a_pass(repo, monkeypatch):
    from conftest import do_run

    seen = {}

    def timed_out_execute(argv, cwd, env, timeout):
        seen["deadline"] = timeout
        return None, "partial output", True, "process tree terminated (taskkill /T exit 0)"

    monkeypatch.setattr(runner, "execute", timed_out_execute)
    _, res = do_run(repo)
    assert res["executed"] and seen["deadline"]
    for rec in res["records"]:
        assert rec["result"] != "PASSED" and rec["failure_class"] == "timeout"
        assert "deadline of" in rec["output_summary"] and "process tree terminated" in rec["output_summary"]


_GIT_BASH = Path(r"C:\Program Files\Git\usr\bin\bash.exe")


def _msys_chain(tmp_path: Path, pid_file: Path) -> list[str]:
    """The real PostgreSQL runner shape: cmd -> bash wrapper (EXIT trap) -> `bash inner.sh` -> ( subshell ) -> python.
    taskkill /T loses this chain (MSYS re-parenting) and left the python process alive in a real hang."""
    py = Path(sys.executable).as_posix()
    inner = tmp_path / "inner.sh"
    inner.write_text("#!/bin/bash\n( \"%s\" -c \"import os,time; open(r'%s','w').write(str(os.getpid())); time.sleep(300)\" )\n"
                     % (py, pid_file.as_posix()), newline="\n")
    outer = tmp_path / "outer.sh"
    outer.write_text("#!/bin/bash\ntrap 'echo trap' EXIT\nbash \"%s\"\n" % inner.as_posix(), newline="\n")
    cmd = tmp_path / "chain.cmd"
    cmd.write_text('@"%s" "%s" %%*\r\n' % (_GIT_BASH, outer.as_posix()), newline="")
    return [str(cmd)]


def test_b_timeout_kills_a_descendant_that_escapes_taskkill_through_msys_bash(tmp_path):
    import pytest
    if os.name != "nt" or not _GIT_BASH.is_file():
        pytest.skip("Windows with Git bash only (the MSYS re-parenting case)")
    pid_file = tmp_path / "python.pid"
    t0 = time.time()
    rc, out, timed_out, note = runner.execute(_msys_chain(tmp_path, pid_file), tmp_path, dict(os.environ), 10)
    elapsed = time.time() - t0
    py = _wait_pid_file(pid_file, 5)
    try:
        assert timed_out and rc is None
        assert elapsed < 60, elapsed                                  # the pipe is released: no 30 s reader wait
        assert "job object terminated" in note, note
        assert "output pipe still held" not in note, note
        end = time.time() + 15
        while _alive(py) and time.time() < end:
            time.sleep(0.5)
        assert not _alive(py), "the python under MSYS bash survived the deadline"
    finally:
        if _alive(py):
            subprocess.run(["taskkill", "/F", "/PID", str(py)], capture_output=True)


def test_b_a_descendant_left_running_after_a_normal_exit_is_terminated_and_reported(tmp_path):
    import pytest
    if os.name != "nt":
        pytest.skip("Job Object cleanup is Windows-specific (POSIX uses the process group)")
    pid_file = tmp_path / "orphan.pid"
    code = ("import subprocess, sys; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'], "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); open(sys.argv[1], 'w').write(str(c.pid))")
    rc, out, timed_out, note = runner.execute([sys.executable, "-c", code, str(pid_file)], tmp_path, dict(os.environ), 60)
    orphan = _wait_pid_file(pid_file, 5)
    try:
        assert rc == 0 and not timed_out
        assert "leftover descendant" in note, note                     # recorded, never silent
        end = time.time() + 15
        while _alive(orphan) and time.time() < end:
            time.sleep(0.5)
        assert not _alive(orphan), "an orphaned test worker outlived the run"
    finally:
        if _alive(orphan):
            subprocess.run(["taskkill", "/F", "/PID", str(orphan)], capture_output=True)
