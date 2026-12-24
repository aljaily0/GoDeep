"""Phase 4+5 kernel: execution profiles, plan scope/coverage and the execution workflow (no git, no Docker)."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone

import pytest

from aurora.engineering.execution import (EXECUTION_WORKFLOW_NAME, PROFILES, PlanScopeError, ProfileUnavailable,
                                          engineering_execution_workflow, get_profile, plan_coverage, profile_json,
                                          scope_from_plan)
from aurora.ports import InMemoryKillSwitchStore
from aurora.workflow import AdvanceStatus, InMemoryWorkflowHistoryStore, InProcessWorkflowEngine, NonRetryableError

IMAGE = "mirror.gcr.io/library/python@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34"


def plan(changes=None, est=1):
    return {"objective": "x", "resource_estimate": {"complexity": "small", "estimated_files_changed": est},
            "proposed_changes": changes if changes is not None else
            [{"description": "d", "paths": ["src/app.py"], "change_type": "modify"}]}


# ------------------------------------------------------------------ profiles
def test_exactly_one_profile_with_the_pinned_image_and_fixed_commands():
    assert set(PROFILES) == {"python-unittest"}
    p = get_profile("python-unittest")
    assert p.image == IMAGE and p.network == "none" and p.cpus == 1 and p.memory == "1g" and p.pids == 128
    assert p.build_command == ("python", "-m", "compileall", "-q", ".")
    assert p.test_command == ("python", "-m", "unittest", "discover", "-v")
    assert p.timeout_seconds == 300 and p.output_limit_chars == 20000 and p.dependency_install == "none"
    assert p.known_limitations
    with pytest.raises(Exception):
        p.image = "x"                                     # frozen


@pytest.mark.parametrize("bad", ["node-jest", "", "PYTHON-UNITTEST", None, 5, "../x"])
def test_unknown_profile_is_unavailable(bad):
    with pytest.raises(ProfileUnavailable) as ei:
        get_profile(bad)
    assert ei.value.code == "execution_profile_unavailable"


def test_profile_json_is_plain_json():
    import json
    d = profile_json(get_profile("python-unittest"))
    json.dumps(d)
    assert d["test_command"] == ["python", "-m", "unittest", "discover", "-v"] and d["image"] == IMAGE


# ------------------------------------------------------------------ scope
def test_scope_is_the_exact_planned_paths_and_denies_tests_and_dependencies_by_default():
    s = scope_from_plan(plan())
    assert s.allowed_paths == ("src/app.py",) and not s.allow_test_changes and not s.allow_dependency_changes
    assert s.max_files == 1 and s.max_changed_lines >= 400


def test_scope_max_files_follows_estimate_but_never_below_the_planned_paths():
    p = plan([{"description": "d", "paths": ["a.py", "b.py", "c.py"], "change_type": "modify"}], est=1)
    assert scope_from_plan(p).max_files == 3
    assert scope_from_plan(plan(est=9)).max_files == 9
    assert scope_from_plan(plan(est=10_000)).max_files == 50
    assert scope_from_plan(plan(est=-4)).max_files == 1


def test_test_change_type_allows_tests_and_exact_derived_test_names_only():
    p = plan([{"description": "d", "paths": ["pkg/calc.py"], "change_type": "modify"},
              {"description": "t", "paths": ["tests/test_other.py"], "change_type": "test"}])
    s = scope_from_plan(p)
    assert s.allow_test_changes
    assert "tests/test_other.py" in s.allowed_paths and "pkg/tests/test_calc.py" in s.allowed_paths
    assert "tests/test_calc.py" in s.allowed_paths and not any("*" in a for a in s.allowed_paths)
    assert "other/test_x.py" not in s.allowed_paths


def test_dependency_changes_only_for_config_on_a_dependency_file():
    cfg = plan([{"description": "d", "paths": ["requirements.txt"], "change_type": "config"}])
    assert scope_from_plan(cfg).allow_dependency_changes
    assert not scope_from_plan(plan([{"description": "d", "paths": ["requirements.txt"],
                                      "change_type": "modify"}])).allow_dependency_changes
    assert not scope_from_plan(plan([{"description": "d", "paths": ["settings.ini"],
                                      "change_type": "config"}])).allow_dependency_changes


@pytest.mark.parametrize("path", ["../x.py", "/etc/passwd", "C:/x.py", "a\\b.py", "src/*.py", "a/b[1].py", "a/./b.py"])
def test_unsafe_or_glob_planned_paths_are_refused(path):
    with pytest.raises(PlanScopeError) as ei:
        scope_from_plan(plan([{"description": "d", "paths": [path], "change_type": "modify"}]))
    assert ei.value.code == "scope_invalid"


def test_plan_without_paths_has_no_scope():
    with pytest.raises(PlanScopeError) as ei:
        scope_from_plan(plan([]))
    assert ei.value.code == "scope_empty"


def test_coverage_findings():
    p = plan([{"description": "d", "paths": ["a.py", "b.py", "gone.py"], "change_type": "modify"},
              {"description": "d", "paths": ["gone.py"], "change_type": "delete"}])
    f = plan_coverage(p, ["a.py", "evil.py"])
    by = {(x["code"], x["path"]): x["severity"] for x in f}
    assert by[("scope_violation", "evil.py")] == "error"
    assert by[("plan_step_not_covered", "b.py")] == "warning"
    assert ("plan_step_not_covered", "a.py") not in by and ("scope_violation", "a.py") not in by
    # gone.py is planned as modify first (dedup keeps the first change_type) -> reported, not a delete skip
    assert plan_coverage(plan(), ["src/app.py"]) == []
    assert not [x for x in plan_coverage(plan([{"description": "d", "paths": ["x.py"], "change_type": "delete"}]),
                                         ["x.py"])]


# ------------------------------------------------------------------ workflow
INP = {"tenant_id": "t1", "task_id": 7, "execution_id": "ex1", "trace_id": "tr", "repository_id": 3,
       "plan_version": 1, "plan_digest": "d", "execution_request_id": 5, "requested_by": "user:1"}
ORDER = ["exe.authorize", "exe.prepare_workspace", "exe.generate", "exe.validate_patch", "exe.build_test",
         "exe.verify", "exe.finalize"]


class Rig:
    def __init__(self):
        self.store = InMemoryWorkflowHistoryStore()
        self.now = datetime(2031, 1, 1, tzinfo=timezone.utc)
        self.log: list[tuple[str, dict]] = []
        self.valid, self.allowed, self.verdict = True, True, "pass"
        self.fail_once: dict[str, Exception] = {}
        self.acts = {n: self._mk(n) for n in ORDER + ["exe.fail"]}

    def _mk(self, name):
        def act(inp, key):
            self.log.append((name, copy.deepcopy(inp)))
            exc = self.fail_once.pop(name, None)
            if exc:
                raise exc
            return getattr(self, "_" + name.split(".")[1])(inp)
        return act

    def _authorize(self, i): return {}
    def _prepare_workspace(self, i): return {"workspace_ref": "W1"}
    def _generate(self, i): return {"proposal_ref": "P1"}
    def _validate_patch(self, i): return {"valid": self.valid, "validation_ref": "V1", "error": "scope_violation"}
    def _build_test(self, i): return {"allowed": self.allowed, "checks_ref": "C1"}
    def _verify(self, i): return {"verdict": self.verdict, "verification_ref": "R1"}
    def _finalize(self, i): return {"result_tree": "abc", "result_ref": "F1"}
    def _fail(self, i): return {}

    def engine(self):
        return InProcessWorkflowEngine(self.store, {EXECUTION_WORKFLOW_NAME: engineering_execution_workflow},
                                       self.acts, worker_id="w1", clock=lambda: self.now,
                                       kill_switches=InMemoryKillSwitchStore())

    def drive(self, iid="exe:7:ex1"):
        eng = self.engine()
        eng.start(iid, EXECUTION_WORKFLOW_NAME, INP, "t1")
        for _ in range(60):
            r = eng.advance(iid)
            if r.status == AdvanceStatus.WAITING:
                self.now = r.wake_at + timedelta(seconds=1)
                continue
            return r
        raise AssertionError("did not settle")

    def names(self):
        return [n for n, _ in self.log]


def test_workflow_name_and_happy_path_order_with_refs_threaded():
    assert EXECUTION_WORKFLOW_NAME == "engineering_execution/1"
    rig = Rig()
    r = rig.drive()
    assert r.status == AdvanceStatus.COMPLETED and rig.names() == ORDER
    assert r.result == {"status": "succeeded", "result_tree": "abc", "result_ref": "F1"}
    fin = dict(rig.log)["exe.finalize"]
    assert fin["workspace_ref"] == "W1" and fin["proposal_ref"] == "P1" and fin["checks_ref"] == "C1" \
        and fin["verification_ref"] == "R1" and fin["tenant_id"] == "t1" and fin["plan_digest"] == "d"


@pytest.mark.parametrize("attr,value,stage,error,last", [
    ("valid", False, "validate_patch", "scope_violation", "exe.validate_patch"),
    ("allowed", False, "build_test", "checks_failed", "exe.build_test"),
    ("verdict", "inconclusive", "verify", "verdict_inconclusive", "exe.verify"),
    ("verdict", "fail", "verify", "verdict_fail", "exe.verify"),
])
def test_gate_failures_skip_finalize_and_go_to_fail(attr, value, stage, error, last):
    rig = Rig()
    setattr(rig, attr, value)
    r = rig.drive()
    assert "exe.finalize" not in rig.names() and rig.names()[-2:] == [last, "exe.fail"]
    assert r.result == {"status": "failed", "stage": stage, "error": error}
    assert dict(rig.log)["exe.fail"]["stage"] == stage and dict(rig.log)["exe.fail"]["error"] == error


def test_generation_is_never_retried_but_other_transients_are():
    rig = Rig()
    rig.fail_once["exe.generate"] = RuntimeError("provider_error")
    r = rig.drive()
    assert rig.names().count("exe.generate") == 1 and r.result["stage"] == "generate" and rig.names()[-1] == "exe.fail"
    rig2 = Rig()
    rig2.fail_once["exe.prepare_workspace"] = RuntimeError("x")
    r2 = rig2.drive()
    assert rig2.names().count("exe.prepare_workspace") == 2 and r2.result["status"] == "succeeded"


def test_non_retryable_failure_in_build_test():
    rig = Rig()
    rig.fail_once["exe.build_test"] = NonRetryableError("docker_unavailable")
    r = rig.drive()
    assert rig.names() == ORDER[:5] + ["exe.fail"] and r.result["stage"] == "build_test"
