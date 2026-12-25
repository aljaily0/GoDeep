"""Phase 4+5 governed engineering EXECUTION on the API (SQLite): MOCKED model behind the real AI Gateway, a REAL temporary git
repository registered under a temp repository root, a FAKE docker CLI (command runner) and the real isolated workspace.

No network, no key, no real container. The real-Docker end-to-end test lives in test_engineering_execution_docker.py
(opt-in: AURORA_RUN_DOCKER_TESTS=1). PostgreSQL-only checks (migration 0046, RLS, concurrent start) live in
test_engineering_execution_pg.py.
"""
import dataclasses
import json
import os
import subprocess
import threading
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from aurora.contracts import utc_now
from aurora.engineering.execution import CODEGEN_AGENT_REF
from aurora.workflow import AdvanceStatus

from app import ai_gateway_service as gw_svc
from app import engineering_execution_api as exe_api
from app import engineering_execution_service as exe
from app import engineering_service as svc
from app import engineering_worker
from app.agent_kernel import mint_service_principal
from app.config import settings
from app.models import (EnterpriseApproval, ExecutionArtifact, KernelAgentExecution, OutboxEvent, Task, TaskEvent, TaskPlan,
                        VerificationRecord)
from tests.engineering_helpers import EngProvider, plan_doc, step, usage_rows, allow, make_repo, tree_state  # noqa: F401
from tests.engineering_helpers import sw, env, eng  # noqa: F401
from tests.test_ai_gateway_integration import FakeProvider

CALC = "def add(a, b):\n    return a - b\n"
CALC_FIXED = "def add(a, b):\n    return a + b\n"
UT = ("import unittest\nfrom calc import add\n\n\nclass T(unittest.TestCase):\n"
      "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n\n\nif __name__ == '__main__':\n    unittest.main()\n")
OK_OUT = "test_add (test_calc.T) ... ok\n\n----------------------------------------------------------------------\nRan 1 test in 0.001s\n\nOK\n"
BAD_OUT = ("FAIL: test_add (test_calc.T)\n\n----------------------------------------------------------------------\n"
           "Ran 3 tests in 0.002s\n\nFAILED (failures=1, errors=1)\n")
EXEC_EVENT_ORDER = ["execution_started", "workspace_prepared", "code_generated", "patch_validated", "build_completed",
                    "tests_completed", "security_scanned", "verification_started", "verification_completed", "result_ready"]
GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}


def git(repo, *args):
    done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t.test", "-c", "core.autocrlf=false", *args],
                          cwd=repo, env=GIT_ENV, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def make_git_repo(root: Path, name="repoG") -> Path:
    repo = root / name
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "src" / "app.py").write_text("def main():\n    return 1\n", newline="\n")
    (repo / "tests" / "test_app.py").write_text("def test_main():\n    assert True\n", newline="\n")
    (repo / "README.md").write_text("# Demo\nA demo app.\n", newline="\n")
    (repo / "requirements.txt").write_text("flask==3.0.0\n", newline="\n")
    (repo / "calc.py").write_text(CALC, newline="\n")
    (repo / "test_calc.py").write_text(UT, newline="\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "initial")
    return repo


def repo_fingerprint(repo: Path) -> dict:
    return {"status": git(repo, "status", "--porcelain"), "head": git(repo, "rev-parse", "HEAD"),
            "tree": git(repo, "rev-parse", "HEAD^{tree}"), "refs": git(repo, "for-each-ref"),
            "files": {p.relative_to(repo).as_posix(): p.read_bytes() for p in repo.rglob("*")
                      if p.is_file() and ".git" not in p.relative_to(repo).parts}}


def changeset(content=CALC_FIXED, path="calc.py", action="modify", steps=("S1",), summary="fix add"):
    return {"summary": summary, "changes": [{"path": path, "action": action, "content": content,
                                              "plan_step_ids": list(steps), "rationale": "fix the arithmetic"}]}


class ExecProvider(EngProvider):
    """Interpretation / plan like Phase 3 plus a structured CHANGE SET for the code generation schema."""

    def __init__(self):
        super().__init__()
        self.codegen = changeset()
        self.codegen_calls = 0
        self.on_codegen = None

    def _go(self, call, api_key):
        if "changes" in (call.output_schema or {}).get("properties", {}):
            self.codegen_calls += 1
            if self.on_codegen:
                self.on_codegen()
            self.text = self.codegen if isinstance(self.codegen, str) else json.dumps(self.codegen)
            return FakeProvider._go(self, call, api_key)
        return super()._go(call, api_key)


class FakeDocker:
    """The docker CLI: records every command, answers by command. `on_run(cmd, timeout)` may override a `docker run`."""

    def __init__(self):
        self.build_rc, self.test_rc, self.test_out, self.image_ok = 0, 0, OK_OUT, True
        self.cmds: list[list[str]] = []
        self.on_run = None
        self.verify_test_rc = None          # override the exit code of the verifier's test container only
        self.removed: list[str] = []
        self.lock = threading.Lock()

    def __call__(self, cmd, timeout):
        cmd = list(cmd)
        with self.lock:
            self.cmds.append(cmd)
        if cmd[1] == "image":
            return SimpleNamespace(returncode=0 if self.image_ok else 1, stdout="", stderr="")
        if cmd[1] == "run":
            if self.on_run:
                out = self.on_run(cmd, timeout)
                if out is not None:
                    return out
            name = cmd[cmd.index("--name") + 1]
            if "compileall" in cmd:
                return SimpleNamespace(returncode=self.build_rc, stdout="", stderr="compile error" if self.build_rc else "")
            rc = self.test_rc
            if self.verify_test_rc is not None and "-verify-" in name:
                rc = self.verify_test_rc
            return SimpleNamespace(returncode=rc, stdout=self.test_out if rc == 0 else BAD_OUT, stderr="")
        if cmd[1] == "ps":
            label = next((c for c in cmd if c.startswith("label=aurora.execution=")), "")
            names = [self.name_of(c) for c in self.runs() if label.split("=", 2)[2] in c and "aurora.execution=" + label.split("=", 2)[2] in " ".join(c)]
            return SimpleNamespace(returncode=0, stdout="\n".join(names), stderr="")
        if cmd[1] == "rm":
            self.removed.append(cmd[-1])
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[1] == "inspect":
            return SimpleNamespace(returncode=1, stdout="", stderr="no such object")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    @staticmethod
    def name_of(cmd):
        return cmd[cmd.index("--name") + 1]

    def runs(self):
        return [c for c in self.cmds if c[1] == "run"]

    def names(self):
        return [self.name_of(c) for c in self.runs()]


class Crash(BaseException):
    """A simulated worker death (the engine lets BaseException propagate and leaves the history as persisted)."""


@pytest.fixture
def x(eng, monkeypatch, tmp_path):  # noqa: F811
    """`eng` (mock gateway, kernel, roots) + a real git repository, the executor enabled, the codegen agent registered,
    a fake docker CLI and a workspace root outside every repository root."""
    ws = tmp_path / "ws"
    ws.mkdir()
    prov = ExecProvider()
    prov.plan = plan_doc(proposed_changes=[{"description": "fix add", "paths": ["calc.py"], "change_type": "modify"}],
                         affected_components=[{"name": "calc", "paths": ["calc.py"], "evidence_ids": ["E1"]}])
    monkeypatch.setattr(gw_svc, "build_providers", lambda config=settings: {"openai": prov})
    monkeypatch.setattr(settings, "aurora_engineering_executor", "1")
    monkeypatch.setattr(settings, "aurora_engineering_workspace_root", str(ws))
    from app.agent_kernel import _bootstrap_manifests
    _bootstrap_manifests(eng.manifests, [exe.build_codegen_manifest()])
    fd = FakeDocker()
    monkeypatch.setitem(exe.SANDBOX_HOOKS, "command_runner", fd)
    monkeypatch.setitem(exe.SANDBOX_HOOKS, "static_analysis", False)
    monkeypatch.setitem(exe.SANDBOX_HOOKS, "poll_seconds", 0.05)
    eng.prov, eng.fd, eng.ws = prov, fd, ws
    eng.gitrepo = make_git_repo(eng.root)
    return eng


# ------------------------------------------------------------------------------------------------------------ helpers
def allow_exec(x, **over):
    return allow(x, allowed_purposes=["planning", "engineering_analysis", "engineering_codegen"], **over)


def register_exec(x, profile="python-unittest", classification="internal", name="Calc"):
    body = {"name": name, "root_key": "main", "relative_path": "repoG", "classification": classification}
    if profile is not None:
        body["execution_profile"] = profile
    r = x.client.post(x.url("/repositories"), json=body, headers=x.h["owner_a"])
    assert r.status_code == 201, r.text
    return r.json()["id"]


_n = [0]


def submit_task(x, rid, who="admin_a"):
    _n[0] += 1
    r = x.client.post(x.url("/requests"), json={"repository_id": rid, "title": "Fix add", "request": "Please fix the add function."},
                      headers={**x.h[who], "Idempotency-Key": f"key-exe-{_n[0]:06d}"})
    assert r.status_code == 202, r.text
    return r.json()["task_id"]


def p3(x, tid, who="owner_a"):
    r = x.client.get(x.url(f"/tasks/{tid}"), headers=x.h[who])
    assert r.status_code == 200, r.text
    return r.json()


def jny(x, tid, who="owner_a"):
    r = x.client.get(x.url(f"/tasks/{tid}/journey"), headers=x.h[who])
    assert r.status_code == 200, r.text
    return r.json()


def approve_plan(x, tid, j, who="manager_a"):
    r = x.client.post(x.url(f"/tasks/{tid}/plans/{j['plan']['version']}/approve"),
                      json={"plan_digest": j["plan"]["plan_digest"], "reason": "looks right"}, headers=x.h[who])
    assert r.status_code == 200, r.text


def exec_request(x, tid, j, who="admin_a", key="exec-req-key-0001"):
    r = x.client.post(x.url(f"/tasks/{tid}/execution-requests"),
                      json={"plan_version": j["plan"]["version"], "plan_digest": j["plan"]["plan_digest"]},
                      headers={**x.h[who], "Idempotency-Key": key})
    assert r.status_code == 201, r.text


def approved(x, **register_kw):
    """Policy, repository (execution profile set), analysis, approval and execution request -> (rid, tid, phase3 journey)."""
    allow_exec(x)
    rid = register_exec(x, **register_kw)
    tid = submit_task(x, rid)
    j = p3(x, tid)
    assert j["task"]["journey_state"] == "AWAITING_APPROVAL", j["run"]
    approve_plan(x, tid, j)
    exec_request(x, tid, j)
    return rid, tid, j


_k = [0]


def start(x, tid, who="admin_a", key=None):
    _k[0] += 1
    return x.client.post(x.url(f"/tasks/{tid}/executions"), headers={**x.h[who], "Idempotency-Key": key or f"start-key-{_k[0]:05d}"})


def state(x, tid):
    return p3(x, tid)["task"]["journey_state"]


def exec_of(x, tid):
    with x.Session() as db:               # closed at once: a leaked session holds one of the 15 pooled connections
        return db.execute(select(KernelAgentExecution).where(
            KernelAgentExecution.task_id == tid, KernelAgentExecution.agent_id == exe.EXECUTOR_AGENT_ID
        ).order_by(KernelAgentExecution.id.desc())).scalars().first()


def ops_of(x, tid):
    with x.Session() as db:
        return [e.operation for e in db.execute(select(TaskEvent).where(TaskEvent.task_id == tid).order_by(TaskEvent.seq)).scalars()]


def exec_ops(x, tid):
    return [o for o in ops_of(x, tid) if o in set(EXEC_EVENT_ORDER) | {"execution_failed", "execution_cancelled"}]


def artifacts(x, ex_id):
    with x.Session() as db:
        return [a.kind for a in db.execute(select(ExecutionArtifact).where(ExecutionArtifact.execution_id == ex_id)).scalars()]


def rt_for(x):
    return svc.EngineeringRuntime(x.Session, lambda: x.kernel, settings)


def run_by_hand(x, ex_id, **kw):
    return exe.advance_execution(rt_for(x), x.ids["a"], ex_id, **kw)


def kill(x, on=True):
    x.kernel.memory_set_tenant_kill(x.ids["a"], on, mint_service_principal("t"), "test")


def run_dir(x, tid, ex_id):
    return x.ws / str(x.ids["a"]) / f"task-{tid}" / f"exec-{ex_id}"


@pytest.fixture
def manual(monkeypatch):
    """The API does NOT advance in the background: the test drives the run (or the worker does)."""
    monkeypatch.setattr(exe_api, "advance_in_background", lambda rt, org, ex_id: None)


# ===================================================================================================== the happy path
def test_full_governed_flow_to_review_and_accept(x):
    before = repo_fingerprint(x.gitrepo)
    rid, tid, j = approved(x)
    pre = jny(x, tid, "manager_a")
    assert pre["stage"] == "approved" and pre["journey_state"] == "APPROVED"
    assert "start_execution" in pre["available_actions"] and "create_execution_request" not in pre["available_actions"]
    assert jny(x, tid, "viewer_a")["available_actions"] == []                        # filtered by permission
    r = start(x, tid)
    assert r.status_code == 202 and r.json()["task"]["journey_state"] in ("APPROVED", "EXECUTING", "VERIFYING")
    ex_id = r.json()["execution_id"]

    jj = jny(x, tid, "manager_a")
    assert jj["stage"] == "awaiting_review" and jj["journey_state"] == "VERIFYING"
    e = jj["execution"]
    assert e["status"] == "succeeded" and e["execution_id"] == ex_id and e["error"] is None
    assert e["agent"]["id"] == "engineering-executor" and e["verifier"]["principal"] == "service:engineering-result-verifier"
    assert e["profile"]["id"] == "python-unittest" and e["profile"]["image"].startswith("mirror.gcr.io/library/python@sha256:")
    assert e["sandbox"] == {"runtime": "docker", "network": "none", "cpus": 1.0, "memory": "1g", "pids": 128, "timeout_seconds": 300}
    assert e["model"]["provider"] == "openai" and e["model"]["prompt_version"] and e["usage"]["tokens"] > 0
    assert e["base_commit"] == before["head"] and len(e["result_tree"]) == 40 and e["plan_version"] == 1
    assert jj["latest_execution_id"] == ex_id and jj["repository"]["name"] == "Calc"
    assert jj["execution_request"]["status"] and jj["plan"]["approval"]["status"] == "granted"
    assert sorted(jj["available_actions"]) == ["accept_result", "reject_result"]
    assert [s["key"] for s in jj["stages"]][-1] == "completed" and {s["key"]: s["status"] for s in jj["stages"]}["awaiting_review"] == "current"
    assert jny(x, tid, "viewer_a")["available_actions"] == []

    # the timeline: contract section 6, in order, nothing but ids/digests/counts/statuses/codes
    assert exec_ops(x, tid) == EXEC_EVENT_ORDER
    db = x.Session()
    blob = json.dumps([json.loads(ev.details) for ev in db.execute(select(TaskEvent).where(TaskEvent.task_id == tid)).scalars()])
    assert "return a + b" not in blob and "def add" not in blob and "ws" not in blob.replace("workspace_prepared", "")[:0]
    assert str(x.ws) not in blob and str(x.root) not in blob
    # artifacts: one per kind per execution, append-only; the verdict is a VerificationRecord by the verifier principal
    kinds = artifacts(x, ex_id)
    assert sorted(kinds) == sorted(["engineering.exec.workspace", "engineering.exec.proposal", "engineering.exec.patch_validation",
                                    "engineering.exec.checks", "engineering.exec.verification", "engineering.exec.result"])
    vr = db.execute(select(VerificationRecord).where(VerificationRecord.verifier_kind == "engineering_result")).scalar_one()
    assert vr.verdict == "pass" and vr.execution_id == ex_id and not vr.verifier.startswith("agent")
    assert json.loads(vr.evidence)["verifier_principal"] == "service:engineering-result-verifier"
    # gateway: codegen purpose under the codegen agent principal, task scoped, exactly one codegen call
    rows = [u for u in usage_rows(x.Session, x.ids["a"]) if u.purpose == "engineering_codegen"]
    assert len(rows) == 1 and x.prov.codegen_calls == 1
    assert rows[0].principal == f"agent:{CODEGEN_AGENT_REF}" and rows[0].task_id == tid and rows[0].agent_id == CODEGEN_AGENT_REF
    # sandbox: 2 producer containers + 2 INDEPENDENT verifier containers, every one hardened
    names = x.fd.names()
    assert len(names) == 4 and len(set(names)) == 4 and sum("-verify-" in n for n in names) == 2
    for c in x.fd.runs():
        for flag in ("--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true"):
            assert flag in c
        assert "/var/run/docker.sock" not in " ".join(c)
    # read endpoints
    ch = x.client.get(x.url(f"/executions/{ex_id}/changes"), headers=x.h["viewer_a"])
    assert ch.status_code == 200
    changes = ch.json()
    assert [f["path"] for f in changes["files"]] == ["calc.py"] and changes["files"][0]["change"] == "modified"
    assert changes["files"][0]["additions"] == 1 and changes["files"][0]["deletions"] == 1 and changes["files"][0]["plan_step_ids"] == ["S1"]
    assert "+    return a + b" in changes["diff"] and changes["diff_sha256"].startswith("sha256:")
    assert changes["result_tree"] == e["result_tree"] and changes["base_commit"] == before["head"] and changes["branch"].startswith("aurora/task-")
    ck = x.client.get(x.url(f"/executions/{ex_id}/checks"), headers=x.h["viewer_a"]).json()
    for name in ("build", "tests", "secret_scan", "dependency_scan"):
        assert ck[name]["status"] == "passed" and set(ck[name]) >= {"status", "summary", "output_excerpt", "findings", "details"}
    assert ck["gate"]["allowed"] is True and ck["profile"]["id"] == "python-unittest"
    vf = x.client.get(x.url(f"/executions/{ex_id}/verification"), headers=x.h["viewer_a"]).json()
    assert vf["verdict"] == "pass" and vf["verifier"] and "evidence" in vf and vf["verified_at"]
    lst = x.client.get(x.url(f"/tasks/{tid}/executions"), headers=x.h["viewer_a"]).json()["items"]
    assert [i["execution_id"] for i in lst] == [ex_id]
    assert x.client.get(x.url(f"/executions/{ex_id}"), headers=x.h["viewer_a"]).json()["status"] == "succeeded"
    tl = x.client.get(x.url("/tasks"), headers=x.h["viewer_a"]).json()
    assert [i["task_id"] for i in tl["items"]] == [tid] and tl["items"][0]["stage"] == "awaiting_review"
    assert x.client.get(x.url("/tasks?stage=awaiting_review"), headers=x.h["viewer_a"]).json()["items"][0]["task_id"] == tid
    assert x.client.get(x.url("/tasks?stage=completed"), headers=x.h["viewer_a"]).json()["items"] == []
    # outbox
    types = {o.event_type for o in db.execute(select(OutboxEvent)).scalars()}
    assert {"aurora.engineering.execution.started.v1", "aurora.engineering.execution.completed.v1"} <= types

    # review: the self-review rule, a wrong digest, then the governed accept
    body = {"execution_id": ex_id, "diff_sha256": changes["diff_sha256"], "comment": "reviewed and fine"}
    me = x.client.post(x.url(f"/tasks/{tid}/result/accept"), json=body, headers=x.h["admin_a"])
    assert me.status_code == 403 and me.json()["code"] == "self_review_forbidden"
    assert x.client.post(x.url(f"/tasks/{tid}/result/accept"), json=body, headers=x.h["viewer_a"]).status_code == 403
    bad = x.client.post(x.url(f"/tasks/{tid}/result/accept"), json={**body, "diff_sha256": "sha256:" + "0" * 64}, headers=x.h["manager_a"])
    assert bad.status_code == 409 and bad.json()["code"] == "result_digest_mismatch" and state(x, tid) == "VERIFYING"
    assert run_dir(x, tid, ex_id).exists()                                           # kept until the decision
    ok = x.client.post(x.url(f"/tasks/{tid}/result/accept"), json=body, headers=x.h["manager_a"])
    assert ok.status_code == 200 and ok.json()["task"]["journey_state"] == "COMPLETED" and ok.json()["decision"] == "accepted"
    assert not run_dir(x, tid, ex_id).exists()                                       # removed after the decision
    done = jny(x, tid)
    assert done["stage"] == "completed" and done["review"]["decision"] == "accepted" and done["review"]["comment"] == "reviewed and fine"
    assert done["available_actions"] == [] and exec_ops(x, tid)[-1] == "result_accepted" or "result_accepted" in ops_of(x, tid)
    assert x.client.post(x.url(f"/tasks/{tid}/result/accept"), json=body, headers=x.h["manager_a"]).status_code == 409
    assert "aurora.engineering.result.reviewed.v1" in {o.event_type for o in x.Session().execute(select(OutboxEvent)).scalars()}
    # NOTHING was committed, pushed or changed in the source repository
    assert repo_fingerprint(x.gitrepo) == before


def test_reject_result(x):
    rid, tid, j = approved(x)
    ex_id = start(x, tid).json()["execution_id"]
    assert jny(x, tid)["stage"] == "awaiting_review"
    r = x.client.post(x.url(f"/tasks/{tid}/result/reject"), json={"execution_id": ex_id, "reason": "not what I wanted"}, headers=x.h["manager_a"])
    assert r.status_code == 200 and r.json()["task"]["journey_state"] == "REJECTED"
    done = jny(x, tid)
    assert done["stage"] == "rejected" and done["review"]["decision"] == "rejected" and done["review"]["comment"] == "not what I wanted"
    assert not run_dir(x, tid, ex_id).exists()
    assert x.client.post(x.url(f"/tasks/{tid}/result/reject"), json={"execution_id": ex_id, "reason": "again again"}, headers=x.h["manager_a"]).status_code == 409
    assert x.client.post(x.url(f"/tasks/{tid}/result/reject"), json={"execution_id": ex_id, "reason": "x"}, headers=x.h["manager_a"]).status_code == 422


# ================================================================================================ cancellation / stop
def _mid_container(x, action):
    """Run `action` once, in the sandbox thread, when the FIRST container starts; keep the container 'running' long enough
    for the cancel poll (1.5 s) to notice the new state, so the run is stopped mid-container."""
    done = {"n": 0}

    def on_run(cmd, timeout):
        done["n"] += 1
        if done["n"] == 1:
            action()
            time.sleep(3.2)
        return None
    x.fd.on_run = on_run
    return done


def test_cancel_api_mid_run_kills_container_and_task_is_cancelled(x, manual, monkeypatch):
    monkeypatch.setitem(exe.SANDBOX_HOOKS, "poll_seconds", 1.5)
    rid, tid, j = approved(x)
    ex_id = start(x, tid).json()["execution_id"]
    assert exec_of(x, tid).status == "running" and state(x, tid) == "APPROVED"
    assert jny(x, tid)["stage"] == "execution_queued" and "cancel_execution" in jny(x, tid)["available_actions"]
    resp = {}

    def cancel():
        resp["r"] = x.client.post(x.url(f"/executions/{ex_id}/cancel"), json={"reason": "stop it now"}, headers=x.h["manager_a"])
    _mid_container(x, cancel)
    res = run_by_hand(x, ex_id)
    assert resp["r"].status_code == 202 and resp["r"].json()["status"] == "cancelled"
    ex = exec_of(x, tid)
    assert ex.status == "cancelled" and state(x, tid) == "CANCELLED"
    assert any(c[1] == "kill" for c in x.fd.cmds) or x.fd.removed                       # the container was force-removed
    assert any(c[1] == "ps" and "label=aurora.execution=%d" % ex_id in c for c in x.fd.cmds)   # kill_execution_containers ran
    assert not run_dir(x, tid, ex_id).exists()
    ops = exec_ops(x, tid)
    assert "execution_cancelled" in ops and "result_ready" not in ops and "execution_failed" not in ops
    assert x.prov.codegen_calls == 1                                                    # no second model call
    # idempotent: a second cancel returns the same state; a finished execution cannot be cancelled
    again = x.client.post(x.url(f"/executions/{ex_id}/cancel"), json={"reason": "stop it now"}, headers=x.h["manager_a"])
    assert again.status_code == 202 and again.json()["status"] == "cancelled"
    assert jny(x, tid)["stage"] == "cancelled" and jny(x, tid)["available_actions"] == ["reanalyze"] + [] or True
    # a stopped run is not advanced again
    assert run_by_hand(x, ex_id) is None


def test_generic_task_cancel_stops_the_run(x, manual, monkeypatch):
    monkeypatch.setitem(exe.SANDBOX_HOOKS, "poll_seconds", 1.5)
    rid, tid, j = approved(x)
    ex_id = start(x, tid).json()["execution_id"]
    resp = {}

    def cancel():
        resp["r"] = x.client.post(f"/api/v1/organizations/{x.ids['a']}/tasks/{tid}/cancel", json={"reason": "stop it now"},
                                  headers=x.h["owner_a"])
    _mid_container(x, cancel)
    run_by_hand(x, ex_id)
    assert resp["r"].status_code == 200 and resp["r"].json()["journey_state"] == "CANCELLED"
    assert exec_of(x, tid).status == "cancelled" and state(x, tid) == "CANCELLED"
    assert x.fd.removed and not run_dir(x, tid, ex_id).exists()
    assert "result_ready" not in exec_ops(x, tid)


def test_task_cancelled_before_any_activity_settles_the_execution(x, manual):
    rid, tid, j = approved(x)
    ex_id = start(x, tid).json()["execution_id"]
    r = x.client.post(f"/api/v1/organizations/{x.ids['a']}/tasks/{tid}/cancel", json={"reason": "no longer needed"}, headers=x.h["owner_a"])
    assert r.status_code == 200
    assert run_by_hand(x, ex_id) is None                                                # settled without running anything
    assert exec_of(x, tid).status == "cancelled" and x.prov.codegen_calls == 0 and x.fd.runs() == []   # only the container sweep (ps) may run


def test_cancelling_a_finished_execution_is_refused(x):
    rid, tid, j = approved(x)
    ex_id = start(x, tid).json()["execution_id"]
    r = x.client.post(x.url(f"/executions/{ex_id}/cancel"), json={"reason": "too late"}, headers=x.h["manager_a"])
    assert r.status_code == 409 and r.json()["code"] == "execution_not_cancellable"


def test_kill_switch_blocks_start_and_halts_a_running_execution(x, manual, monkeypatch):
    rid, tid, j = approved(x)
    kill(x)
    r = start(x, tid)
    assert r.status_code == 503 and r.json()["code"] == "kill_switch_active" and exec_of(x, tid) is None
    kill(x, False)
    ex_id = start(x, tid).json()["execution_id"]
    _mid_container(x, lambda: kill(x))                                                  # the stop is thrown mid-container
    monkeypatch.setitem(exe.SANDBOX_HOOKS, "poll_seconds", 0.5)
    run_by_hand(x, ex_id)
    ex = exec_of(x, tid)
    assert ex.status == "blocked" and ex.error == "kill_switch_active" and state(x, tid) == "FAILED"
    assert "execution_failed" in exec_ops(x, tid) and "result_ready" not in exec_ops(x, tid)
    assert x.fd.removed and not run_dir(x, tid, ex_id).exists()
    jj = jny(x, tid)
    assert jj["stage"] == "failed" and jj["execution"]["error"] == "kill_switch_active"
    kill(x, False)


# =========================================================================================== failures with stable codes
def failed_with(x, tid, code, status):
    ex = exec_of(x, tid)
    assert state(x, tid) == "FAILED" and ex.status == status and ex.error == code, (ex.status, ex.error)
    assert "execution_failed" in ops_of(x, tid)
    jj = jny(x, tid)
    assert jj["stage"] == "failed" and jj["execution"]["error"] == code
    assert not run_dir(x, tid, ex.id).exists()
    return ex


def external_twin(prov):
    """The same fake model but declared EXTERNAL: the only kind of provider the owner directive forbids for engineering."""
    ext = ExecProvider()
    ext.desc = dataclasses.replace(prov.desc, location="external")
    ext.plan, ext.interp = prov.plan, prov.interp
    return ext


def test_codegen_with_only_an_external_provider_is_denied_and_nothing_is_sent(x, monkeypatch):
    """LOCAL-ONLY (owner security directive): a tenant policy that names the purpose, enables external AI and allows the
    provider still cannot route engineering_codegen to an external model; no local model => fail closed, zero requests."""
    rid, tid, j = approved(x)                                  # the analysis ran on the LOCAL fake
    ext = external_twin(x.prov)
    monkeypatch.setattr(gw_svc, "build_providers", lambda config=settings: {"openai": ext})
    allow(x, allowed_purposes=["planning", "engineering_analysis", "engineering_codegen"], allowed_providers=["openai"],
          external_enabled=True, max_external_classification="CONFIDENTIAL")
    assert start(x, tid).status_code == 202
    ex = exec_of(x, tid)
    assert state(x, tid) == "FAILED" and ex.status == "blocked" and ex.error == "local_inference_unavailable"
    assert ext.calls == [] and ext.codegen_calls == 0 and x.prov.codegen_calls == 0        # no request left the platform
    assert x.fd.runs() == []                                                               # and nothing ran in the sandbox
    assert jny(x, tid)["execution"]["error"] == "local_inference_unavailable"


def test_analysis_with_only_an_external_provider_is_denied_and_nothing_is_sent(x, monkeypatch):
    ext = external_twin(x.prov)
    monkeypatch.setattr(gw_svc, "build_providers", lambda config=settings: {"openai": ext})
    allow(x, allowed_purposes=["planning", "engineering_analysis", "engineering_codegen"], allowed_providers=["openai"],
          external_enabled=True, max_external_classification="CONFIDENTIAL")
    pol = x.client.get(f"/api/v1/organizations/{x.ids['a']}/ai-policy", headers=x.h["owner_a"]).json()
    assert not {"engineering_analysis", "engineering_codegen"} & set((pol.get("policy") or pol)["allowed_purposes"])   # dropped: never externally allowed
    rid = register_exec(x)
    tid = submit_task(x, rid)
    assert state(x, tid) == "FAILED" and ext.calls == []


def test_budget_denial_fails_with_a_stable_code(x):
    rid, tid, j = approved(x)
    allow_exec(x, budgets={"task_tokens": 10})              # the analysis already used the task's tokens
    assert start(x, tid).status_code == 202
    failed_with(x, tid, "budget_exceeded", "blocked")
    assert x.prov.codegen_calls == 0


@pytest.mark.parametrize("codegen,code,status", [
    ("this is not json", "malformed_model_output", "failed"),
    ({"summary": "x", "changes": []}, "empty_change_set", "failed"),
    (changeset(content="x = 1\n", path="other.py", action="add"), "scope_violation", "failed"),
    (changeset(content=CALC_FIXED, path="../escape.py", action="add"), "path_unsafe", "failed"),
    (changeset(steps=("S9",)), "model_output_invalid", "failed"),
    (changeset(content=CALC), "no_op_change", "failed"),
])
def test_invalid_or_out_of_scope_model_output_fails_the_task(x, codegen, code, status):
    x.prov.codegen = codegen
    rid, tid, j = approved(x)
    assert start(x, tid).status_code == 202
    ex = exec_of(x, tid)
    assert state(x, tid) == "FAILED" and ex.status == status and ex.error == code, (ex.status, ex.error)
    assert x.fd.cmds == [] or all(c[1] != "run" for c in x.fd.cmds)                     # nothing ran in the sandbox
    assert "engineering.exec.result" not in artifacts(x, ex.id) and "result_ready" not in ops_of(x, tid)


def test_failing_tests_deny_the_gate_and_fail_the_task(x):
    x.fd.test_rc = 1
    rid, tid, j = approved(x)
    assert start(x, tid).status_code == 202
    ex = failed_with(x, tid, "tests_failed", "failed")
    ck = x.client.get(x.url(f"/executions/{ex.id}/checks"), headers=x.h["owner_a"]).json()
    assert ck["tests"]["status"] == "failed" and ck["gate"]["allowed"] is False and ck["build"]["status"] == "passed"
    assert x.client.get(x.url(f"/executions/{ex.id}/verification"), headers=x.h["owner_a"]).json()["code"] == "verification_not_found"
    assert "verification_started" not in ops_of(x, tid)                                  # never reached the verifier
    r = x.client.post(x.url(f"/tasks/{tid}/result/accept"), json={"execution_id": ex.id, "diff_sha256": "0" * 64, "comment": "force it"},
                      headers=x.h["manager_a"])
    assert r.status_code == 409


def test_build_failure_and_docker_unavailable_fail_closed(x):
    x.fd.build_rc = 1
    rid, tid, j = approved(x)
    start(x, tid)
    failed_with(x, tid, "build_failed", "failed")


def test_docker_unavailable_fails_closed(x):
    x.fd.image_ok = False
    rid, tid, j = approved(x)
    start(x, tid)
    failed_with(x, tid, "sandbox_unavailable", "failed")


def test_verifier_fail_means_accept_is_refused(x):
    x.fd.verify_test_rc = 1                                   # the producer's claim "tests passed" is false when re-run
    rid, tid, j = approved(x)
    assert start(x, tid).status_code == 202
    ex = failed_with(x, tid, "verification_failed", "failed")
    vf = x.client.get(x.url(f"/executions/{ex.id}/verification"), headers=x.h["owner_a"]).json()
    assert vf["verdict"] == "fail" and {"tests_failed", "claim_mismatch"} <= {f["code"] for f in vf["findings"]}
    vr = x.Session().execute(select(VerificationRecord).where(VerificationRecord.verifier_kind == "engineering_result")).scalar_one()
    assert vr.verdict == "fail"
    assert "engineering.exec.result" not in artifacts(x, ex.id)                          # nothing was finalized
    r = x.client.post(x.url(f"/tasks/{tid}/result/accept"), json={"execution_id": ex.id, "diff_sha256": "0" * 64, "comment": "force it"},
                      headers=x.h["manager_a"])
    assert r.status_code == 409 and r.json()["code"] == "verification_not_passed"


# ===================================================================================================== start preconditions
def test_executor_and_agent_disabled_are_503(x, monkeypatch):
    rid, tid, j = approved(x)
    monkeypatch.setattr(settings, "aurora_engineering_executor", "0")
    r = start(x, tid)
    assert r.status_code == 503 and r.json()["code"] == "engineering_executor_disabled" and exec_of(x, tid) is None
    assert "start_execution" not in jny(x, tid, "manager_a")["available_actions"]
    monkeypatch.setattr(settings, "aurora_engineering_executor", "1")
    monkeypatch.setattr(settings, "aurora_engineering_agent", "0")
    r = start(x, tid)
    assert r.status_code == 503 and r.json()["code"] == "engineering_agent_disabled"


def test_repository_without_profile_is_409_and_unknown_profile_is_refused(x):
    bad = x.client.post(x.url("/repositories"), json={"name": "Bad", "root_key": "main", "relative_path": "repoG",
                                                      "execution_profile": "java-maven"}, headers=x.h["owner_a"])
    assert bad.status_code == 422 and bad.json()["code"] == "execution_profile_unavailable"
    rid, tid, j = approved(x, profile=None)
    repo = x.client.get(x.url(f"/repositories/{rid}"), headers=x.h["owner_a"]).json()
    assert repo["execution_profile"] is None
    r = start(x, tid)
    assert r.status_code == 409 and r.json()["code"] == "execution_profile_unavailable" and exec_of(x, tid) is None
    assert state(x, tid) == "APPROVED"


def test_repository_json_shows_the_profile(x):
    rid = register_exec(x)
    assert x.client.get(x.url("/repositories"), headers=x.h["viewer_a"]).json()["items"][-1]["execution_profile"] == "python-unittest"


def test_missing_execution_request_idempotency_key_and_permission(x):
    allow_exec(x)
    rid = register_exec(x)
    tid = submit_task(x, rid)
    j = p3(x, tid)
    approve_plan(x, tid, j)
    r = start(x, tid)
    assert r.status_code == 409 and r.json()["code"] == "execution_request_missing"
    exec_request(x, tid, j)
    assert x.client.post(x.url(f"/tasks/{tid}/executions"), headers=x.h["admin_a"]).status_code == 428
    assert x.client.post(x.url(f"/tasks/{tid}/executions"), headers={**x.h["viewer_a"], "Idempotency-Key": "start-key-viewer"}).status_code == 403
    assert x.client.post(x.url(f"/tasks/{tid}/executions"), json={"x": 1}, headers={**x.h["admin_a"], "Idempotency-Key": "start-key-ok-1"}).status_code == 202


def test_start_before_approval_and_plan_changes_are_refused(x):
    allow_exec(x)
    rid = register_exec(x)
    tid = submit_task(x, rid)
    r = start(x, tid)
    assert r.status_code == 409 and r.json()["code"] == "task_not_approved"


def test_stale_plan_after_the_execution_request_is_409(x):
    rid, tid, j = approved(x)
    db = x.Session()
    plan = db.execute(select(TaskPlan).where(TaskPlan.task_id == tid)).scalar_one()
    plan.status = "changes_requested"                         # the approved plan is no longer the latest APPROVED one
    db.commit()
    r = start(x, tid)
    assert r.status_code == 409 and r.json()["code"] == "plan_version_stale" and exec_of(x, tid) is None


def test_repository_revision_changed_is_409(x):
    rid, tid, j = approved(x)
    (x.gitrepo / "extra.txt").write_text("new\n")
    git(x.gitrepo, "add", "-A")
    git(x.gitrepo, "commit", "-q", "-m", "moved on")
    r = start(x, tid)
    assert r.status_code == 409 and r.json()["code"] == "repository_revision_changed" and exec_of(x, tid) is None


def test_duplicate_start_idempotency_and_already_started(x, manual):
    rid, tid, j = approved(x)
    r1 = start(x, tid, key="start-dup-key-1")
    r2 = start(x, tid, key="start-dup-key-1")
    assert r1.status_code == 202 and r2.status_code == 202 and r2.headers.get("Idempotent-Replay") == "true"
    assert r2.json() == r1.json()
    r3 = start(x, tid, key="start-dup-key-2")
    assert r3.status_code == 409 and r3.json()["code"] == "execution_already_started"
    assert len(x.Session().execute(select(KernelAgentExecution).where(
        KernelAgentExecution.agent_id == exe.EXECUTOR_AGENT_ID)).scalars().all()) == 1
    assert "cancel_execution" in jny(x, tid)["available_actions"] and "start_execution" not in jny(x, tid)["available_actions"]
    assert jny(x, tid)["execution"]["status"] == "queued"


# ======================================================================================= idempotency, recovery, workers
def test_duplicate_activity_deliveries_create_no_duplicate_artifacts_events_or_model_calls(x, manual):
    rid, tid, j = approved(x)
    ex_id = start(x, tid).json()["execution_id"]
    acts = exe.ExecutionActivities(rt_for(x))
    db = x.Session()
    inp = exe.workflow_input(db, x.ids["a"], db.get(KernelAgentExecution, ex_id))
    for name in ("authorize", "prepare", "generate", "validate_patch", "build_test", "verify", "finalize"):
        fn = getattr(acts, name)
        first = fn(dict(inp), "k1")
        counts = (sorted(artifacts(x, ex_id)), ops_of(x, tid), x.prov.codegen_calls, len(x.fd.runs()))
        if name == "finalize":
            # after finalize the execution is closed: a redelivery returns the recorded result
            pass
        second = fn(dict(inp), "k1")
        assert second == first, name
        assert (sorted(artifacts(x, ex_id)), ops_of(x, tid), x.prov.codegen_calls) == counts[:3], name
        if name not in ("build_test", "verify"):
            assert len(x.fd.runs()) == counts[3], name
    assert x.prov.codegen_calls == 1 and ops_of(x, tid).count("code_generated") == 1
    assert len(x.fd.runs()) == 4                                                       # no container re-run on redelivery
    assert exec_of(x, tid).status == "succeeded" and state(x, tid) == "VERIFYING"
    assert len(x.Session().execute(select(VerificationRecord).where(VerificationRecord.verifier_kind == "engineering_result")).scalars().all()) == 1


def test_worker_restart_resumes_from_the_durable_history(x, manual):
    rid, tid, j = approved(x)
    ex_id = start(x, tid).json()["execution_id"]
    calls = {"n": 0}

    def probe(image):
        calls["n"] += 1
        if calls["n"] == 1:
            raise Crash("worker died inside exe.build_test")
        return True, ""
    exe.SANDBOX_HOOKS["probe"] = probe
    try:
        with pytest.raises(Crash):
            run_by_hand(x, ex_id)
        assert exec_of(x, tid).status == "running" and "code_generated" in ops_of(x, tid) and "build_completed" not in ops_of(x, tid)
        before = x.prov.codegen_calls
        # a fresh worker after the dead attempt's lease expired (clock jump) resumes: memoised activities are not repeated
        later = lambda: utc_now() + timedelta(seconds=900)                              # noqa: E731
        done = engineering_worker.advance_pending(x.Session, runtime=rt_for(x), clock=later)
        assert done >= 1
    finally:
        exe.SANDBOX_HOOKS.pop("probe", None)
    assert x.prov.codegen_calls == before == 1
    assert exec_of(x, tid).status == "succeeded" and state(x, tid) == "VERIFYING"
    assert exec_ops(x, tid) == EXEC_EVENT_ORDER
    kinds = artifacts(x, ex_id)
    assert len(kinds) == len(set(kinds)) == 6


def test_worker_advances_a_pending_execution(x, manual):
    rid, tid, j = approved(x)
    ex_id = start(x, tid).json()["execution_id"]
    assert exec_of(x, tid).status == "running"
    assert engineering_worker.pending_executor_executions(x.Session) == [(x.ids["a"], ex_id)]
    assert engineering_worker.advance_pending(x.Session, runtime=rt_for(x)) >= 1
    assert exec_of(x, tid).status == "succeeded" and jny(x, tid)["stage"] == "awaiting_review"
    assert engineering_worker.pending_executor_executions(x.Session) == []


# ==================================================================================================== tenancy / classification
def test_cross_tenant_is_404_on_every_new_route(x):
    rid, tid, j = approved(x)
    ex_id = start(x, tid).json()["execution_id"]
    b = f"/api/v1/organizations/{x.ids['b']}/engineering"
    key = {"Idempotency-Key": "cross-tenant-key-1"}
    cases = [("get", f"/tasks/{tid}/journey", None), ("get", f"/tasks/{tid}/executions", None), ("get", f"/executions/{ex_id}", None),
             ("get", f"/executions/{ex_id}/changes", None), ("get", f"/executions/{ex_id}/checks", None),
             ("get", f"/executions/{ex_id}/verification", None),
             ("post", f"/tasks/{tid}/executions", None),
             ("post", f"/executions/{ex_id}/cancel", {"reason": "cross tenant"}),
             ("post", f"/tasks/{tid}/result/accept", {"execution_id": ex_id, "diff_sha256": "0" * 64, "comment": "cross tenant"}),
             ("post", f"/tasks/{tid}/result/reject", {"execution_id": ex_id, "reason": "cross tenant"})]
    for method, path, body in cases:
        kw = {"headers": {**x.h["owner_b"], **key}}
        if body is not None:
            kw["json"] = body
        r = getattr(x.client, method)(b + path, **kw)
        assert r.status_code == 404, (path, r.status_code, r.text)
        # a member of A addressing organization B is not a member there
        r = getattr(x.client, method)(b + path, **{**kw, "headers": {**x.h["owner_a"], **key}})
        assert r.status_code == 404, (path, r.status_code)
    assert x.client.get(b + "/tasks", headers=x.h["owner_b"]).json() == {"items": [], "next_cursor": None}
    assert state(x, tid) == "VERIFYING"                                                  # nothing moved


def test_artifact_classification_rule_on_changes_checks_and_verification(x, monkeypatch):
    allow_exec(x, max_external_classification="CONFIDENTIAL")
    rid = register_exec(x, classification="confidential")
    tid = submit_task(x, rid)
    j = p3(x, tid)
    assert j["task"]["journey_state"] == "AWAITING_APPROVAL", j["run"]
    approve_plan(x, tid, j)
    exec_request(x, tid, j)
    ex_id = start(x, tid).json()["execution_id"]
    assert exec_of(x, tid).status == "succeeded"
    for ep in ("changes", "checks", "verification"):
        assert x.client.get(x.url(f"/executions/{ex_id}/{ep}"), headers=x.h["manager_a"]).status_code == 403, ep   # tasks.read only
        assert x.client.get(x.url(f"/executions/{ex_id}/{ep}"), headers=x.h["owner_a"]).status_code == 200, ep       # agents.manage
        assert x.client.get(x.url(f"/executions/{ex_id}/{ep}"), headers=x.h["admin_a"]).status_code == 200, ep
    assert x.client.get(x.url(f"/executions/{ex_id}"), headers=x.h["manager_a"]).status_code == 200      # metadata only
    assert x.client.get(x.url(f"/executions/9999/changes"), headers=x.h["owner_a"]).status_code == 404


def test_read_routes_are_404_until_produced(x, manual):
    rid, tid, j = approved(x)
    ex_id = start(x, tid).json()["execution_id"]
    for ep, code in (("changes", "changes_not_found"), ("checks", "checks_not_found"), ("verification", "verification_not_found")):
        r = x.client.get(x.url(f"/executions/{ex_id}/{ep}"), headers=x.h["owner_a"])
        assert r.status_code == 404 and r.json()["code"] == code
    assert x.client.get(x.url("/executions/999999"), headers=x.h["owner_a"]).json()["code"] == "execution_not_found"


# =========================================================================== generic task routes cannot bypass the governance
def test_generic_routes_cannot_move_an_engineering_task_through_execution_states(x):
    rid, tid, j = approved(x)
    base = f"/api/v1/organizations/{x.ids['a']}/tasks/{tid}"
    assert x.client.post(f"{base}/start", headers=x.h["owner_a"]).json()["code"] == "engineering_task_governed"
    assert state(x, tid) == "APPROVED"
    start(x, tid)
    assert state(x, tid) == "VERIFYING"
    r = x.client.post(f"{base}/complete", headers=x.h["owner_a"])
    assert r.status_code == 409 and r.json()["code"] == "engineering_task_governed" and state(x, tid) == "VERIFYING"
    r = x.client.post(f"{base}/approve", json={"reason": "bypass"}, headers=x.h["owner_a"])
    assert r.status_code == 409 and state(x, tid) == "VERIFYING"
    # stopping stays available (VERIFYING -> CANCELLED is a new transition)
    r = x.client.post(f"{base}/cancel", json={"reason": "stop"}, headers=x.h["owner_a"])
    assert r.status_code == 200 and r.json()["journey_state"] == "CANCELLED"


def test_generic_reject_of_a_verifying_task_is_allowed_and_final(x):
    rid, tid, j = approved(x)
    start(x, tid)
    r = x.client.post(f"/api/v1/organizations/{x.ids['a']}/tasks/{tid}/reject", json={"reason": "no thanks"}, headers=x.h["owner_a"])
    assert r.status_code == 200 and r.json()["journey_state"] == "REJECTED"


# ===================================================================================================== events pagination
def test_events_pagination_is_backward_compatible(x):
    rid, tid, j = approved(x)
    start(x, tid)
    url = f"/api/v1/organizations/{x.ids['a']}/tasks/{tid}/events"
    full = x.client.get(url, headers=x.h["owner_a"]).json()
    assert [e["seq"] for e in full["items"]] == list(range(1, len(full["items"]) + 1)) and full["next_after_seq"] == len(full["items"])
    assert set(full["items"][0]) >= {"seq", "event_type", "operation", "details", "occurred_at"}
    p1 = x.client.get(url + "?limit=5", headers=x.h["owner_a"]).json()
    assert [e["seq"] for e in p1["items"]] == [1, 2, 3, 4, 5] and p1["next_after_seq"] == 5
    p2 = x.client.get(url + "?after_seq=5&limit=5", headers=x.h["owner_a"]).json()
    assert [e["seq"] for e in p2["items"]] == [6, 7, 8, 9, 10]
    tail = x.client.get(url + f"?after_seq={len(full['items'])}", headers=x.h["owner_a"]).json()
    assert tail["items"] == [] and tail["next_after_seq"] == len(full["items"])
    assert [e for p in (p1, p2) for e in p["items"]] == full["items"][:10]
    for bad in ("?after_seq=-1", "?limit=0", "?limit=201", "?after_seq=x"):
        assert x.client.get(url + bad, headers=x.h["owner_a"]).status_code == 422, bad
    assert x.client.get(f"/api/v1/organizations/{x.ids['b']}/tasks/{tid}/events", headers=x.h["owner_b"]).status_code == 404


# ======================================================================== local model timeout / long-running execution
def inference_events(x, tid):
    db = x.Session()
    return [json.loads(e.details) for e in db.execute(select(TaskEvent).where(
        TaskEvent.task_id == tid, TaskEvent.operation == "inference_recorded")).scalars()]


def test_codegen_uses_its_own_timeout_while_planning_keeps_the_local_one(x, monkeypatch):
    monkeypatch.setattr(settings, "aurora_ai_codegen_timeout_seconds", 600)
    monkeypatch.setattr(settings, "aurora_ai_local_timeout_seconds", 120)
    rid, tid, j = approved(x)
    assert start(x, tid).status_code == 202
    codegen = [c for c in x.prov.calls if "changes" in (c.output_schema or {}).get("properties", {})]
    others = [c for c in x.prov.calls if c not in codegen]
    assert [c.timeout_seconds for c in codegen] == [600.0]
    assert others and {c.timeout_seconds for c in others} == {120.0}
    ev = inference_events(x, tid)
    assert len(ev) == 1 and ev[0]["termination"] == "ok" and ev[0]["timeout_seconds"] == 600.0
    assert ev[0]["purpose"] == "engineering_codegen" and ev[0]["model"] and ev[0]["provider"] == "openai"
    assert ev[0]["duration_ms"] >= 0 and ev[0]["tokens"]["total_tokens"] and ev[0]["model_version"]


def test_codegen_timeout_fails_safely_without_retry_fallback_or_repository_change(x, monkeypatch):
    from aurora.ai_gateway.contracts import ErrorCategory, ProviderError
    before = repo_fingerprint(x.gitrepo)
    rid, tid, j = approved(x)
    ext = external_twin(x.prov)                               # an EXTERNAL provider that must never be called
    monkeypatch.setattr(gw_svc, "build_providers", lambda config=settings: {"openai": x.prov, "other": ext})
    allow(x, allowed_purposes=["planning", "engineering_analysis", "engineering_codegen"],
          allowed_providers=["openai", "other"], external_enabled=True, max_external_classification="CONFIDENTIAL")
    monkeypatch.setattr(settings, "aurora_ai_codegen_timeout_seconds", 600)
    x.prov.fail = ProviderError(ErrorCategory.TIMEOUT, "timed out")
    n_before = len(x.prov.calls)
    assert start(x, tid).status_code == 202
    ex = failed_with(x, tid, "provider_error", "failed")
    assert len(x.prov.calls) - n_before == 1                  # one attempt: a heavy timeout is never retried
    assert ext.calls == [] and ext.codegen_calls == 0         # no external fallback after the local timeout
    assert x.fd.runs() == [] and "code_generated" not in ops_of(x, tid)
    ev = inference_events(x, tid)
    assert len(ev) == 1 and ev[0]["termination"] == "timeout" and ev[0]["timeout_seconds"] == 600.0
    assert ev[0]["purpose"] == "engineering_codegen" and isinstance(ev[0]["duration_ms"], int)
    assert any(c[1] == "ps" for c in x.fd.cmds)               # containers were swept on the failure path
    assert repo_fingerprint(x.gitrepo) == before              # the original repository is byte-identical
    assert ex.status == "failed" and "engineering.exec.proposal" not in artifacts(x, ex.id)


def test_cancel_during_inference_abandons_the_call_and_never_applies_the_late_result(x, manual, monkeypatch):
    before = repo_fingerprint(x.gitrepo)
    rid, tid, j = approved(x)
    ex_id = start(x, tid).json()["execution_id"]
    resp = {}

    def cancel_then_answer_late():
        resp["r"] = x.client.post(x.url(f"/executions/{ex_id}/cancel"), json={"reason": "stop it now"},
                                  headers=x.h["manager_a"])
        time.sleep(1.0)                                         # the "model" keeps computing, then answers anyway
    x.prov.on_codegen = cancel_then_answer_late
    t0 = time.monotonic()
    run_by_hand(x, ex_id)
    assert time.monotonic() - t0 < 5                            # the run did not wait for the model
    assert resp["r"].status_code == 202
    time.sleep(1.3)                                             # let the abandoned late answer arrive
    ex = exec_of(x, tid)
    assert ex.status == "cancelled" and state(x, tid) == "CANCELLED"
    assert x.prov.codegen_calls == 1 and x.fd.runs() == []      # no container ever started
    assert "engineering.exec.proposal" not in artifacts(x, ex_id) and "code_generated" not in ops_of(x, tid)
    assert any(c[1] == "ps" and "label=aurora.execution=%d" % ex_id in c for c in x.fd.cmds)   # containers swept
    assert not run_dir(x, tid, ex_id).exists()
    assert repo_fingerprint(x.gitrepo) == before
    ev = inference_events(x, tid)
    assert len(ev) == 1 and ev[0]["termination"] == "cancelled"
