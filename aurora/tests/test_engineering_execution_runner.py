"""Phase 4+5 kernel: run_checks + sandbox wiring. Fake docker command runner for logic; REAL Docker tests are opt-in
(AURORA_RUN_DOCKER_TESTS=1 and the pinned image present locally), exactly like test_swe_center_inc2.py."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from aurora.engineering.execution import (ExecutionCancelled, PreparedWorkspace, build_unified_diff, get_profile,
                                          kill_execution_containers, parse_unittest_counts, run_checks)
from aurora.engineering.execution.sandbox import ProfileSandbox, docker_probe
from aurora.swe_contract import PatchProposal, WorkerIdentity
from aurora.swe_patch import diff_paths, tree_digest

PROFILE = get_profile("python-unittest")
IMAGE = PROFILE.image
CALC = "def add(a, b):\n    return a - b\n"
CALC_FIXED = "def add(a, b):\n    return a + b\n"
UT = ("import unittest\nfrom calc import add\n\n\nclass T(unittest.TestCase):\n"
      "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n\n\nif __name__ == '__main__':\n    unittest.main()\n")
PLAN = {"objective": "fix add", "resource_estimate": {"complexity": "small", "estimated_files_changed": 1},
        "proposed_changes": [{"description": "fix", "paths": ["calc.py"], "change_type": "modify"}]}
AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
OK_OUT = "test_add (test_calc.T) ... ok\n\n----------------------------------------------------------------------\nRan 1 test in 0.001s\n\nOK\n"
BAD_OUT = ("FAIL: test_add (test_calc.T)\n\n----------------------------------------------------------------------\n"
           "Ran 3 tests in 0.002s\n\nFAILED (failures=1, errors=1)\n")


def make_ws(tmp_path, files=None) -> PreparedWorkspace:
    root = tmp_path / "ws"
    run_dir = root / "task-1" / "exec-e1"
    co = run_dir / "checkout"
    co.mkdir(parents=True)
    for p, t in (files or {"calc.py": CALC, "test_calc.py": UT}).items():
        (co / p).parent.mkdir(parents=True, exist_ok=True)
        (co / p).write_bytes(t.encode())
    return PreparedWorkspace(root, run_dir, co, tmp_path / "src", "a" * 40, tree_digest(co), "aurora/task-1-exec-e1",
                             "1", "e1")


def make_proposal(ws, changes, base=None) -> PatchProposal:
    base = base or {p.relative_to(ws.checkout).as_posix(): p.read_text() for p in ws.checkout.rglob("*") if p.is_file()}
    diff = build_unified_diff(base, changes)
    return PatchProposal.build(order_id="exec-e1", worker=WorkerIdentity(worker_id="engineering-codegen", version="1.0.0"),
                               base_tree_digest=ws.base_tree_digest, diff=diff, touched_paths=diff_paths(diff))


FIX = [{"path": "calc.py", "action": "modify", "content": CALC_FIXED}]


class FakeDocker:
    """Stands in for the docker CLI: records every command; ``run`` answers by the command executed."""

    def __init__(self, build_rc=0, test_rc=0, test_out=OK_OUT, image_ok=True):
        self.build_rc, self.test_rc, self.test_out, self.image_ok = build_rc, test_rc, test_out, image_ok
        self.cmds: list[list[str]] = []
        self.on_run = None

    def __call__(self, cmd, timeout):
        cmd = list(cmd)
        self.cmds.append(cmd)
        if cmd[1] == "image":
            return SimpleNamespace(returncode=0 if self.image_ok else 1, stdout="", stderr="")
        if cmd[1] == "run":
            if self.on_run:
                return self.on_run(cmd, timeout)
            if "compileall" in cmd:
                return SimpleNamespace(returncode=self.build_rc, stdout="", stderr="compile error" if self.build_rc else "")
            return SimpleNamespace(returncode=self.test_rc, stdout=self.test_out, stderr="")
        if cmd[1] == "inspect":
            return SimpleNamespace(returncode=1, stdout="", stderr="no such object")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def runs(self):
        return [c for c in self.cmds if c[1] == "run"]

    def names(self):
        return [c[c.index("--name") + 1] for c in self.runs()]


def checks(ws, proposal, fd, **kw):
    kw.setdefault("static_analysis", False)
    return run_checks(workspace=ws, proposal=proposal, plan_doc=PLAN, profile=PROFILE, tenant_id="t1", task_id=1,
                      execution_id="e1", command_runner=fd, **kw)


# ------------------------------------------------------------------ parsing helpers
def test_unittest_counts():
    assert parse_unittest_counts(OK_OUT) == {"ran": 1, "outcome_ok": 1}
    assert parse_unittest_counts(BAD_OUT) == {"ran": 3, "failures": 1, "errors": 1, "outcome_ok": 0}
    assert parse_unittest_counts("Ran 4 tests in 1s\n\nOK (skipped=2)\n") == {"ran": 4, "skipped": 2, "outcome_ok": 1}
    assert parse_unittest_counts("no summary") == {}


# ------------------------------------------------------------------ run_checks (fake docker)
def test_passing_checks_allow_and_use_profile_commands_in_named_labelled_containers(tmp_path):
    ws = make_ws(tmp_path)
    fd = FakeDocker()
    out = checks(ws, make_proposal(ws, FIX), fd)
    assert out.allowed and out.status == "completed" and out.gate["verdict"] == "allow"
    assert out.build.status == "passed" and out.tests.status == "passed"
    assert out.tests.details["counts"] == {"ran": 1, "outcome_ok": 1} and out.tests.details["returncode"] == 0
    assert "Ran 1 test" in out.tests.output_excerpt and out.secret_scan.status == "passed"
    assert out.dependency_scan.status == "passed" and out.plan_coverage.status == "passed"
    assert out.static_analysis.status == "unavailable" and "swe_run_tests" in out.tools_called
    runs = fd.runs()
    assert len(runs) == 2                                                    # compileall + unittest only (no baseline)
    assert runs[0][-5:] == ["python", "-m", "compileall", "-q", "."]
    assert runs[1][-5:] == ["python", "-m", "unittest", "discover", "-v"]
    for c in runs:
        for flag in ("--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
                     "65532:65532", "--init"):
            assert flag in c
        assert c[c.index("--memory") + 1] == "1g" and c[c.index("--cpus") + 1] == "1" and c[c.index("--pids-limit") + 1] == "128"
        assert c[c.index("--name") + 1].startswith("aurora-job-e1-")
        assert "aurora.execution=e1" in c and IMAGE in c
    assert len(set(fd.names())) == 2 and tuple(fd.names()) == out.containers
    json.dumps(out.to_dict())
    assert set(out.evidence) >= {"swe.patch_applies", "swe.tests_pass", "swe.secret_scan"}
    assert out.patched_tree_digest and out.diff_sha256.startswith("sha256:")


def test_failing_tests_deny_the_gate(tmp_path):
    ws = make_ws(tmp_path)
    fd = FakeDocker(test_rc=1, test_out=BAD_OUT)
    out = checks(ws, make_proposal(ws, FIX), fd)
    assert not out.allowed and out.tests.status == "failed" and out.tests.details["counts"]["failures"] == 1
    assert out.gate["verdict"] == "deny" and any("tests" in r for r in out.gate["reasons"]) and out.build.status == "passed"


def test_build_failure_denies_even_if_tests_pass(tmp_path):
    ws = make_ws(tmp_path)
    out = checks(ws, make_proposal(ws, FIX), FakeDocker(build_rc=1))
    assert not out.allowed and out.build.status == "failed" and "build failed" in out.gate["reasons"]


def test_docker_unavailable_fails_closed_and_runs_nothing(tmp_path):
    ws = make_ws(tmp_path)
    fd = FakeDocker(image_ok=False)
    out = checks(ws, make_proposal(ws, FIX), fd)
    assert not out.allowed and out.status == "unavailable"
    assert out.build.status == "unavailable" and out.tests.status == "unavailable"
    assert fd.runs() == [] and out.gate["verdict"] == "deny" and out.gate["reasons"]
    # a probe that raises (docker CLI missing) behaves the same
    def boom(cmd, t):
        raise FileNotFoundError("docker")
    out2 = checks(make_ws(tmp_path / "b"), make_proposal(make_ws(tmp_path / "c"), FIX), boom)
    assert not out2.allowed and out2.status == "unavailable"


def test_probe_function_reports_reason():
    ok, why = docker_probe(IMAGE, command_runner=FakeDocker(image_ok=False))
    assert not ok and "not present" in why
    assert docker_probe(IMAGE, command_runner=FakeDocker())[0]


def test_out_of_plan_change_is_denied_by_scope_and_coverage(tmp_path):
    ws = make_ws(tmp_path, {"calc.py": CALC, "test_calc.py": UT, "other.py": "x = 1\n"})
    prop = make_proposal(ws, [{"path": "other.py", "action": "modify", "content": "x = 2\n"}] + FIX)
    out = checks(ws, prop, FakeDocker())
    assert not out.allowed and out.plan_coverage.status == "failed"
    assert out.plan_coverage.findings[0]["code"] == "scope_violation" and out.plan_coverage.findings[0]["path"] == "other.py"


def test_test_file_change_is_denied_unless_planned(tmp_path):
    ws = make_ws(tmp_path)
    prop = make_proposal(ws, [{"path": "test_calc.py", "action": "modify", "content": UT + "# x\n"}])
    assert not checks(ws, prop, FakeDocker()).allowed


def test_secret_in_added_lines_is_denied_with_redacted_findings(tmp_path):
    ws = make_ws(tmp_path)
    prop = make_proposal(ws, [{"path": "calc.py", "action": "modify", "content": CALC_FIXED + f"K = '{AWS}'\n"}])
    out = checks(ws, prop, FakeDocker())
    assert not out.allowed and out.secret_scan.status == "failed" and out.secret_scan.findings
    assert AWS not in json.dumps(out.to_dict())


def test_dependency_file_change_is_denied_unless_planned(tmp_path):
    ws = make_ws(tmp_path, {"calc.py": CALC, "test_calc.py": UT, "requirements.txt": "a==1\n"})
    plan = json.loads(json.dumps(PLAN))
    plan["proposed_changes"].append({"description": "d", "paths": ["requirements.txt"], "change_type": "modify"})
    prop = make_proposal(ws, FIX + [{"path": "requirements.txt", "action": "modify", "content": "a==2\n"}])
    out = run_checks(workspace=ws, proposal=prop, plan_doc=plan, profile=PROFILE, tenant_id="t1", task_id=1,
                     execution_id="e1", command_runner=FakeDocker(), static_analysis=False)
    assert not out.allowed and out.dependency_scan.status == "failed"


def test_stale_base_is_denied(tmp_path):
    ws = make_ws(tmp_path)
    prop = make_proposal(ws, FIX)
    (ws.checkout / "calc.py").write_text(CALC + "# drift\n")
    out = checks(ws, prop, FakeDocker())
    assert not out.allowed


def test_static_analysis_runs_when_ruff_exists_and_flags_new_findings(tmp_path):
    from aurora.swe_scan import ruff_available
    if not ruff_available():
        pytest.skip("ruff not installed")
    ws = make_ws(tmp_path)
    good = checks(ws, make_proposal(ws, FIX), FakeDocker(), static_analysis=True)
    assert good.allowed and good.static_analysis.status == "passed"
    bad = checks(make_ws(tmp_path / "b"), make_proposal(make_ws(tmp_path / "c"), [
        {"path": "calc.py", "action": "modify", "content": "import os\n" + CALC_FIXED}]), FakeDocker(), static_analysis=True)
    assert not bad.allowed and bad.static_analysis.status == "failed"


def test_timeout_is_reported_as_failed_and_container_removed(tmp_path):
    ws = make_ws(tmp_path)
    fd = FakeDocker()

    def slow(cmd, timeout):
        if "unittest" in cmd:
            raise subprocess.TimeoutExpired(cmd, timeout, output="partial")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    fd.on_run = slow
    import aurora.engineering.execution.sandbox as sb
    orig = sb._NamedSandbox.__init__

    def quick(self, *a, **kw):
        orig(self, *a, **kw)
        self.cleanup_backoff_seconds = 0
    sb._NamedSandbox.__init__ = quick
    try:
        out = checks(ws, make_proposal(ws, FIX), fd)
    finally:
        sb._NamedSandbox.__init__ = orig
    assert not out.allowed and out.tests.status == "failed" and out.tests.details["timed_out"] is True
    kills = [c for c in fd.cmds if c[1] == "kill"] and [c for c in fd.cmds if c[1] == "rm"]
    assert kills                                                          # kill + rm -f issued for the container


def test_cancel_before_start_runs_nothing(tmp_path):
    ws = make_ws(tmp_path)
    fd = FakeDocker()
    with pytest.raises(ExecutionCancelled):
        checks(ws, make_proposal(ws, FIX), fd, cancel_check=lambda: True)
    assert fd.cmds == []


def test_cancel_after_build_stops_before_the_tests(tmp_path):
    ws = make_ws(tmp_path)
    fd = FakeDocker()
    state = {"n": 0}

    def cancel():
        return any(c[1] == "run" for c in fd.cmds)                       # becomes true once the build container ran
    with pytest.raises(ExecutionCancelled):
        checks(ws, make_proposal(ws, FIX), fd, cancel_check=cancel, poll_seconds=0.01)
    assert len(fd.runs()) == 1 and "compileall" in fd.runs()[0]


def test_cancel_while_a_container_runs_kills_it(tmp_path):
    ws = make_ws(tmp_path)
    fd = FakeDocker()
    killed = threading.Event()
    started = threading.Event()

    def run(cmd, timeout):
        started.set()
        killed.wait(20)
        return SimpleNamespace(returncode=137, stdout="", stderr="killed")
    fd.on_run = run
    orig = fd.__call__.__func__

    def call(cmd, timeout):
        if cmd[1] == "kill":
            killed.set()
        return orig(fd, cmd, timeout)
    fd_call = fd.__class__.__call__
    fd.__class__ = type("FD2", (FakeDocker,), {"__call__": lambda self, c, t: call(c, t)})
    t0 = time.monotonic()
    with pytest.raises(ExecutionCancelled):
        checks(ws, make_proposal(ws, FIX), fd, cancel_check=lambda: started.is_set(), poll_seconds=0.02)
    assert time.monotonic() - t0 < 15 and any(c[1] == "kill" for c in fd.cmds) and any(c[1] == "rm" for c in fd.cmds)


def test_kill_execution_containers_only_removes_aurora_job_containers_of_that_execution():
    calls = []

    def fake(cmd, t):
        calls.append(list(cmd))
        if cmd[1] == "ps":
            return SimpleNamespace(returncode=0, stdout="aurora-job-e1-test-abc\naurora-test-pg\nhis-postgres-5440\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    assert kill_execution_containers("e1", command_runner=fake) == ["aurora-job-e1-test-abc"]
    assert ["docker", "rm", "-f", "aurora-job-e1-test-abc"] in calls and not any("aurora-test-pg" in c for c in calls[1:])
    assert "label=aurora.execution=e1" in calls[0]


def test_sandbox_container_name_and_docker_path_substitution(tmp_path):
    fd = FakeDocker()
    (tmp_path / "w").mkdir()
    box = ProfileSandbox(PROFILE, "Exec 42/../x", "test", command_runner=fd, docker="/opt/docker")
    box.run(tmp_path / "w", ("true",), 5)
    cmd = fd.cmds[0]
    assert cmd[0] == "/opt/docker" and cmd[cmd.index("--name") + 1].startswith("aurora-job-exec-42-x-test-")
    assert box.records[0].returncode == 0 and box.containers


# ------------------------------------------------------------------ REAL Docker (opt-in)
def _docker_ready() -> bool:
    if os.environ.get("AURORA_RUN_DOCKER_TESTS") != "1" or not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


docker = pytest.mark.skipif(not _docker_ready(), reason="set AURORA_RUN_DOCKER_TESTS=1 and have the pinned image locally")


def _containers(exec_id: str) -> str:
    return subprocess.run(["docker", "ps", "-a", "-q", "--filter", f"name=aurora-job-{exec_id}-"],
                          capture_output=True, text=True, timeout=30).stdout.strip()


@docker
def test_real_docker_good_patch_passes_build_and_tests_and_bad_patch_fails(tmp_path):
    ws = make_ws(tmp_path)
    out = checks(ws, make_proposal(ws, FIX), None)
    assert out.allowed, out.gate
    assert out.build.status == "passed" and out.tests.status == "passed" and out.tests.details["counts"]["ran"] == 1
    assert "Ran 1 test" in out.tests.output_excerpt and not _containers("e1")
    ws2 = make_ws(tmp_path / "b")
    bad = checks(ws2, make_proposal(ws2, [{"path": "calc.py", "action": "modify", "content": CALC + "# unchanged logic\n"}]),
                 None)
    assert not bad.allowed and bad.tests.status == "failed" and bad.tests.details["counts"]["failures"] == 1


@docker
def test_real_docker_sandbox_has_no_network_and_readonly_root(tmp_path):
    (tmp_path / "w").mkdir()
    box = ProfileSandbox(PROFILE, "e9", "probe")
    code = ("import socket,sys\ntry:\n s=socket.create_connection(('1.1.1.1',53),3)\nexcept OSError: sys.exit(0)\nsys.exit(7)\n")
    assert box.run(tmp_path / "w", ("python", "-c", code), 150).returncode == 0
    r = box.run(tmp_path / "w", ("python", "-c", "open('/etc/pwn','w')"), 150)
    assert r.returncode != 0 and "Read-only" in r.stderr and not _containers("e9")


@docker
def test_real_docker_timeout_is_enforced_and_container_removed(tmp_path):
    import dataclasses
    slow_test = "import time, unittest\n\nclass T(unittest.TestCase):\n    def test_s(self):\n        time.sleep(60)\n"
    ws = make_ws(tmp_path, {"calc.py": CALC, "test_calc.py": slow_test})
    prof = dataclasses.replace(PROFILE, timeout_seconds=4)
    t0 = time.monotonic()
    out = run_checks(workspace=ws, proposal=make_proposal(ws, FIX), plan_doc=PLAN, profile=prof, tenant_id="t1", task_id=1,
                     execution_id="e1", static_analysis=False)
    assert time.monotonic() - t0 < 60 and not out.allowed
    assert out.tests.status == "failed" and out.tests.details["timed_out"] is True and not _containers("e1")


@docker
def test_real_docker_cancellation_kills_the_running_container(tmp_path):
    slow_test = "import time, unittest\n\nclass T(unittest.TestCase):\n    def test_s(self):\n        time.sleep(120)\n"
    ws = make_ws(tmp_path, {"calc.py": CALC, "test_calc.py": slow_test})
    seen = {}

    def cancel():                                  # fire once the TEST container is up
        seen["up"] = seen.get("up") or "aurora-job-e1-test-" in subprocess.run(
            ["docker", "ps", "-q", "--filter", "name=aurora-job-e1-test-"], capture_output=True, text=True).stdout or \
            bool(subprocess.run(["docker", "ps", "-q", "--filter", "name=aurora-job-e1-test-"],
                                capture_output=True, text=True).stdout.strip())
        return bool(subprocess.run(["docker", "ps", "-q", "--filter", "name=aurora-job-e1-test-"],
                                   capture_output=True, text=True).stdout.strip())
    t0 = time.monotonic()
    with pytest.raises(ExecutionCancelled):
        run_checks(workspace=ws, proposal=make_proposal(ws, FIX), plan_doc=PLAN, profile=PROFILE, tenant_id="t1",
                   task_id=1, execution_id="e1", static_analysis=False, cancel_check=cancel, poll_seconds=0.5)
    assert time.monotonic() - t0 < 90 and not _containers("e1")


@docker
def test_real_docker_host_side_kill_by_label(tmp_path):
    (tmp_path / "w").mkdir()
    box = ProfileSandbox(PROFILE, "e7", "test")
    th = threading.Thread(target=lambda: box.run(tmp_path / "w", ("python", "-c", "import time;time.sleep(60)"), 90))
    th.start()
    for _ in range(60):
        if _containers("e7"):
            break
        time.sleep(0.5)
    assert kill_execution_containers("e7") and not _containers("e7")
    th.join(30)
