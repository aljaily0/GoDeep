"""OPT-IN end-to-end live acceptance of the governed engineering journey (Phase 4+5): REAL local model (Ollama on loopback),
REAL Docker sandbox, a synthetic git repository, the real API/gateway/workflow engine. Nothing external is configured.

Run only with:  AURORA_IT_E2E_LIVE=1 AURORA_RUN_DOCKER_TESTS=1  (plus Docker, the pinned image and Ollama with the model).
Optional: AURORA_IT_E2E_LOCAL_URL (default http://127.0.0.1:11434/v1), AURORA_IT_E2E_LOCAL_MODEL (default qwen2.5-coder:1.5b).

A small local model may legitimately produce a plan or a patch that the deterministic validators / the independent verifier
reject. That is an ACCEPTABLE outcome: the test then asserts the system failed SAFELY (task FAILED, no result artifact, no patch
applied to the source repository, failure visible in the journey, events recorded). Which path happened is printed as
`E2E-LIVE SUMMARY ...` (and appended to $AURORA_IT_E2E_SUMMARY_FILE when set).
"""
import json
import os
import shutil
import subprocess
import time
import urllib.request
from datetime import datetime, timezone

import jwt
import pytest
from datetime import timedelta
from sqlalchemy import select

from app import ai_gateway_service as gw_svc
from app import engineering_execution_api as exe_api
from app import engineering_execution_service as exe
from app import engineering_worker
from aurora.contracts import utc_now
from app.agent_kernel import _bootstrap_manifests
from app.config import settings
from app.security import make_token
from app.models import AIModelApproval, AuthSession, User, now_utc, ExecutionArtifact, Task, TaskEvent, TaskPlan, VerificationRecord
from tests.engineering_helpers import eng, env, sw, usage_rows, allow, tree_state  # noqa: F401
from tests.test_engineering_execution_flow import (EXEC_EVENT_ORDER, approve_plan, artifacts, exec_of, exec_request, exec_ops,
                                                   git, jny, ops_of, p3, repo_fingerprint, rt_for, run_by_hand, start, state)

IMAGE = "mirror.gcr.io/library/python@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34"
LOCAL_URL = os.environ.get("AURORA_IT_E2E_LOCAL_URL", "http://127.0.0.1:11434/v1")
LOCAL_MODEL = os.environ.get("AURORA_IT_E2E_LOCAL_MODEL", "qwen2.5-coder:1.5b")
REAL_BUILD_PROVIDERS = gw_svc.build_providers          # captured before any fixture replaces it with a fake

CALC = "def add(a, b):\n    return a + b\n"
UT = ("import unittest\nfrom calc import add\n\n\nclass TestCalc(unittest.TestCase):\n"
      "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n\n\nif __name__ == '__main__':\n    unittest.main()\n")
REQUEST_TEXT = ("Add a subtract(a, b) function to calc.py that returns a - b, and add a unit test for it "
                "to test_calc.py. Keep the existing add function and its test unchanged.")


def _docker_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, timeout=60).returncode == 0
    except Exception:                                                  # noqa: BLE001
        return False


def _ollama_ready() -> bool:
    try:
        with urllib.request.urlopen(LOCAL_URL.rstrip("/") + "/models", timeout=10) as r:
            return LOCAL_MODEL in r.read().decode("utf-8", "replace")
    except Exception:                                                  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(
    os.environ.get("AURORA_IT_E2E_LIVE") != "1" or os.environ.get("AURORA_RUN_DOCKER_TESTS") != "1"
    or not _docker_ready() or not _ollama_ready(),
    reason="opt-in live E2E: needs AURORA_IT_E2E_LIVE=1, AURORA_RUN_DOCKER_TESTS=1, Docker + the pinned image, Ollama + the model")


def _long_lived_tokens(g, hours=8):
    """The local model needs 15+ minutes per analysis; the default 15-minute access tokens would expire mid-journey.
    Re-mint every seeded user's token with a long lifetime (test-only; same users, same roles)."""
    db = g.Session()
    old_minutes = settings.access_token_minutes
    settings.access_token_minutes = hours * 60
    try:
        for who, hdr in list(g.h.items()):
            tok = hdr["Authorization"].split(" ", 1)[1]
            uid = int(jwt.decode(tok, settings.jwt_secret, algorithms=[settings.jwt_algorithm], options={"verify_exp": False})["sub"])
            u = db.get(User, uid)
            new = make_token(u.id, u.token_version)
            sid = jwt.decode(new, settings.jwt_secret, algorithms=[settings.jwt_algorithm])["sid"]
            db.add(AuthSession(session_id=sid, user_id=u.id, expires_at=now_utc() + timedelta(hours=hours)))
            g.h[who] = {**hdr, "Authorization": f"Bearer {new}"}
        db.commit()
    finally:
        settings.access_token_minutes = old_minutes
        db.close()


def _make_synthetic_repo(root, name="repoLive"):
    repo = root / name
    repo.mkdir(parents=True)
    (repo / "calc.py").write_text(CALC, newline="\n")
    (repo / "test_calc.py").write_text(UT, newline="\n")
    (repo / "README.md").write_text("# calc\nA tiny synthetic calculator.\n", newline="\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "initial")
    return repo


@pytest.fixture
def live(eng, monkeypatch, tmp_path):  # noqa: F811
    """`eng` (org/users/approvals/roots) with the fake provider REPLACED by the real loopback provider and the executor ON."""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(settings, "aurora_ai_providers", "local")
    monkeypatch.setattr(settings, "aurora_local_ai_base_url", LOCAL_URL)
    monkeypatch.setattr(settings, "aurora_local_ai_models", json.dumps([{
        "model_id": LOCAL_MODEL, "context_window": 32768, "max_output_tokens": 8192,
        "capabilities": ["text", "structured_output"], "data_handling": {"retention": "none", "training_use": "no"}}]))
    monkeypatch.setattr(settings, "aurora_ai_local_timeout_seconds", 300)
    monkeypatch.setattr(settings, "aurora_engineering_executor", "1")
    monkeypatch.setattr(settings, "aurora_engineering_workspace_root", str(ws))
    monkeypatch.setattr(settings, "aurora_engineering_docker", "docker")
    gw_svc._PROVIDER_CACHE.clear()
    monkeypatch.setattr(gw_svc, "build_providers", REAL_BUILD_PROVIDERS)
    db = eng.Session()
    for org in eng.ids.values():
        db.add(AIModelApproval(organization_id=org, provider_id="local", model_id=LOCAL_MODEL, status="approved",
                               decided_at=datetime.now(timezone.utc), note="live e2e"))
    db.commit()
    db.close()
    gw_svc.get_health_registry().reset("local")
    _bootstrap_manifests(eng.manifests, [exe.build_codegen_manifest()])
    monkeypatch.setattr(exe_api, "advance_in_background", lambda rt, org, ex_id: None)     # the test drives the run by hand
    for k in ("command_runner", "static_analysis", "poll_seconds", "probe"):
        exe.SANDBOX_HOOKS.pop(k, None)                      # REAL docker CLI, no fakes
    _long_lived_tokens(eng)
    eng.ws = ws
    eng.gitrepo = _make_synthetic_repo(eng.root)
    return eng


def _log(msg):
    line = f"E2E-LIVE {time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    f = os.environ.get("AURORA_IT_E2E_SUMMARY_FILE")
    if f:
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def _summary(lines):
    text = "E2E-LIVE SUMMARY " + json.dumps(lines, sort_keys=True)
    print(text, flush=True)
    f = os.environ.get("AURORA_IT_E2E_SUMMARY_FILE")
    if f:
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")


def _assert_only_local(live_, summary):
    assert settings.aurora_ai_providers == "local" and settings.aurora_openai_models == "" \
        and settings.aurora_gemini_models == "" and settings.aurora_groq_models == "" and settings.aurora_openrouter_models == ""
    assert not settings.aurora_ai_external_egress_enabled
    assert set(gw_svc.build_providers()) == {"local"}
    rows = usage_rows(live_.Session, live_.ids["a"])
    summary["gateway_calls"] = [(r.purpose, r.provider, r.model, r.location, r.outcome, r.error_category, r.total_tokens) for r in rows]
    assert rows, "the gateway recorded no request at all"
    for r in rows:
        assert r.provider in ("local", None) and r.location in ("local", None), (r.purpose, r.provider, r.location)
        if r.provider is not None:
            assert r.model == LOCAL_MODEL


def _event_times(live_, tid):
    db = live_.Session()
    return [(e.operation, e.occurred_at) for e in db.execute(select(TaskEvent).where(TaskEvent.task_id == tid).order_by(TaskEvent.seq)).scalars()]


def _durations(events):
    out, prev = {}, None
    for op, at in events:
        if prev is not None:
            out[op] = round((at - prev).total_seconds(), 1)
        prev = at
    return out


def _assert_safe_failure(live_, tid, before, summary, *, expect_exec):
    j = jny(live_, tid, "manager_a")
    t3 = p3(live_, tid, "manager_a")                       # the Phase 3 view carries the analysis run + plan
    ops = ops_of(live_, tid)
    summary["journey_state"], summary["stage"], summary["events"] = j["journey_state"], j["stage"], ops
    summary["run"] = t3.get("run")
    assert state(live_, tid) == "FAILED", j["journey_state"]
    assert j["stage"] == "failed" and j["journey_state"] == "FAILED"
    assert repo_fingerprint(live_.gitrepo) == before, "the source repository changed on a failed run"
    assert "result_accepted" not in ops and "result_ready" not in ops
    assert ops, "no events recorded"
    if expect_exec:
        ex = exec_of(live_, tid)
        assert ex.status in ("failed", "blocked") and ex.error, (ex.status, ex.error)
        assert "execution_failed" in ops and j["execution"]["error"] == ex.error
        assert "engineering.exec.result" not in artifacts(live_, ex.id)
        summary["exec_error"] = ex.error
        summary["exec_ops"] = exec_ops(live_, tid)
    else:
        assert exec_of(live_, tid) is None
        assert t3["run"] and t3["run"]["error_code"], t3["run"]
        summary["analysis_error"] = t3["run"]["error_code"]
        plan = t3.get("plan")
        if plan:
            summary["plan_status"] = plan["status"]
            summary["plan_issues"] = [i["code"] for i in (plan.get("validation") or {}).get("issues", [])]
            assert plan["status"] != "approved"


def test_engineering_journey_end_to_end_live(live):
    g = live
    summary = {"model": LOCAL_MODEL, "path": None}
    t0 = time.monotonic()
    before = repo_fingerprint(g.gitrepo)

    allow(g, allowed_purposes=["planning", "engineering_analysis", "engineering_codegen"], allowed_providers=[],
          external_enabled=False)
    r = g.client.post(g.url("/repositories"), json={"name": "Calc", "root_key": "main", "relative_path": "repoLive",
                                                    "classification": "internal", "execution_profile": "python-unittest"},
                      headers=g.h["owner_a"])
    assert r.status_code == 201, r.text

    # ---- 2. submit + analysis with the REAL local model (blocks until the background analysis finished)
    ta = time.monotonic()
    _log("submitting request (analysis with the local model starts)")
    r = g.client.post(g.url("/requests"), json={"repository_id": r.json()["id"], "title": "Add subtract", "request": REQUEST_TEXT},
                      headers={**g.h["admin_a"], "Idempotency-Key": "key-e2e-live-000001"})
    assert r.status_code == 202, r.text
    tid = r.json()["task_id"]
    _log(f"analysis returned http={r.status_code}")
    summary["analysis_seconds"] = round(time.monotonic() - ta, 1)
    j = p3(g, tid)
    # A retryable gateway failure (e.g. the slow local model timing out) leaves the analysis ANALYZING for the worker to retry
    # (documented behaviour). Do what the worker does, a bounded number of passes (each may take minutes on a CPU model).
    passes = 0
    while j["task"]["journey_state"] == "ANALYZING" and passes < int(os.environ.get("AURORA_IT_E2E_MAX_RETRY_PASSES", "3")):
        passes += 1
        _log(f"analysis still ANALYZING (retryable gateway error); worker retry pass {passes}")
        later = lambda n=passes: utc_now() + timedelta(seconds=900 * n)          # noqa: E731  (lease/backoff elapsed)
        engineering_worker.advance_pending(g.Session, runtime=rt_for(g), clock=later)
        j = p3(g, tid)
    summary["retry_passes"] = passes
    summary["analysis_state"] = j["task"]["journey_state"]
    try:
        if j["task"]["journey_state"] != "AWAITING_APPROVAL":
            # ---- 4a. SAFE REJECTION at analysis / plan validation (or analysis still retrying: nothing executable yet)
            if j["task"]["journey_state"] == "ANALYZING":
                summary["path"] = "analysis_incomplete_retry_pending"
                assert exec_of(g, tid) is None and repo_fingerprint(g.gitrepo) == before
                assert j["plan"] is None or j["plan"]["status"] != "approved"
                assert g.client.post(g.url(f"/tasks/{tid}/executions"), headers={**g.h["admin_a"], "Idempotency-Key": "start-e2e-live-0"}
                                     ).status_code in (409, 404)
                return
            summary["path"] = "safe_rejection_at_analysis"
            _assert_safe_failure(g, tid, before, summary, expect_exec=False)
            assert g.client.post(g.url(f"/tasks/{tid}/executions"), headers={**g.h["admin_a"], "Idempotency-Key": "start-e2e-live-0"}
                                 ).status_code in (409, 404), "an unapproved task must not be executable"
            return

        # ---- 3. plan accepted: approve (different approver than the requester), request, start, run
        summary["plan_accepted"] = True
        assert j["plan"]["validation"]["valid"] is True
        approve_plan(g, tid, j, who="manager_a")
        exec_request(g, tid, j)
        r = start(g, tid)
        assert r.status_code == 202, r.text
        ex_id = r.json()["execution_id"]
        assert exec_of(g, tid).status == "running" and state(g, tid) == "APPROVED"
        te = time.monotonic()
        _log("execution workflow starts")
        run_by_hand(g, ex_id)
        summary["execution_seconds"] = round(time.monotonic() - te, 1)
        ex = exec_of(g, tid)
        jj = jny(g, tid, "manager_a")
        summary["exec_status"] = ex.status
        summary["event_durations_s"] = _durations(_event_times(g, tid))

        if ex.status == "succeeded":
            summary["path"] = "full_success"
            assert state(g, tid) == "VERIFYING" and jj["stage"] == "awaiting_review"
            assert exec_ops(g, tid) == EXEC_EVENT_ORDER
            e = jj["execution"]
            assert e["status"] == "succeeded" and e["error"] is None and e["verifier"]["principal"] == "service:engineering-result-verifier"
            assert e["model"]["provider"] == "local" and e["profile"]["image"] == IMAGE
            assert e["sandbox"]["network"] == "none" and e["base_commit"] == before["head"] and len(e["result_tree"]) == 40
            vr = g.Session().execute(select(VerificationRecord).where(VerificationRecord.verifier_kind == "engineering_result")).scalar_one()
            assert vr.verdict == "pass"
            ch = g.client.get(g.url(f"/executions/{ex_id}/changes"), headers=g.h["viewer_a"]).json()
            paths = [f["path"] for f in ch["files"]]
            summary["changed_paths"] = paths
            assert "calc.py" in paths and "subtract" in ch["diff"]
            ck = g.client.get(g.url(f"/executions/{ex_id}/checks"), headers=g.h["viewer_a"]).json()
            assert ck["build"]["status"] == "passed" and ck["tests"]["status"] == "passed" and ck["gate"]["allowed"] is True
            assert [s["key"] for s in jj["stages"]][-1] == "completed"
            assert {s["key"]: s["status"] for s in jj["stages"]}["awaiting_review"] == "current"
        else:
            # ---- 4b. SAFE REJECTION during execution (codegen / patch validation / sandbox / verifier)
            summary["path"] = "safe_rejection_in_execution"
            _assert_safe_failure(g, tid, before, summary, expect_exec=True)
            summary["failed_after_event"] = (exec_ops(g, tid) or ["(none)"])[-2:]
        # in every execution outcome nothing was committed, pushed or applied to the source repository
        assert repo_fingerprint(g.gitrepo) == before
        assert git(g.gitrepo, "for-each-ref") == before["refs"] and git(g.gitrepo, "remote") == ""
        # no leftover sandbox containers of this run
        left = subprocess.run(["docker", "ps", "-a", "--filter", "name=aurora-job-", "--format", "{{.Names}}"],
                              capture_output=True, text=True, timeout=60).stdout.split()
        summary["leftover_containers"] = left
    finally:
        summary["total_seconds"] = round(time.monotonic() - t0, 1)
        try:
            _assert_only_local(g, summary)
        finally:
            _summary(summary)
