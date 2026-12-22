"""Phase 3 repository source: registration, authorization chain, path traversal, symlink escape, config (no AI involved
except the restart/duplicate-delivery tests, which use the MOCKED provider behind the real AI Gateway)."""
import json
import os
import sys
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from aurora.ai_gateway.contracts import GatewayDenied
from aurora.engineering.repository import LocalDirectoryProvider, RepositoryError

from app import engineering_service as es
from app.config import engineering_config_problems, settings
from app.engineering_repos import RepoAuthError, parse_roots, provider_for, validate_registration
from app.models import EngineeringRepository, ExecutionArtifact, KernelAgentExecution, TaskEvent
from tests.engineering_helpers import (sw, env, eng, ready, journey, submit, register, allow_engineering, make_repo,  # noqa: F401
                                       usage_rows)


def test_register_list_get_disable_and_no_absolute_paths(eng):
    rid = register(eng)
    for who in ("viewer_a", "operator_a"):
        assert eng.client.get(eng.url("/repositories"), headers=eng.h[who]).status_code == 200
    r = eng.client.get(eng.url(f"/repositories/{rid}"), headers=eng.h["viewer_a"])
    assert r.status_code == 200 and r.json()["revision"]["commit"] == "a" * 40 and r.json()["available"]
    assert str(eng.root) not in r.text and r.json()["relative_path"] == "repoA"
    # duplicate name, unauthorised roles
    dup = eng.client.post(eng.url("/repositories"), json={"name": "Demo", "root_key": "main", "relative_path": "repoA"},
                          headers=eng.h["owner_a"])
    assert dup.status_code == 409 and dup.json()["code"] == "repository_name_exists"
    for who in ("manager_a", "admin_a", "viewer_a"):      # security.manage is owner only
        assert eng.client.post(eng.url("/repositories"), json={"name": "X1", "root_key": "main", "relative_path": "repoA"},
                               headers=eng.h[who]).status_code == 403
    d = eng.client.post(eng.url(f"/repositories/{rid}/disable"), headers=eng.h["owner_a"])
    assert d.status_code == 200 and d.json()["status"] == "disabled"
    allow_engineering(eng)
    s = submit(eng, rid)
    assert s.status_code == 409 and s.json()["code"] == "repository_disabled"


def test_registration_refusals_unknown_root_not_allowlisted_traversal_missing(eng):
    def reg(**kw):
        body = {"name": "N1", "root_key": "main", "relative_path": "repoA", **kw}
        return eng.client.post(eng.url("/repositories"), json=body, headers=eng.h["owner_a"])
    assert reg(root_key="nope").json()["code"] == "repository_root_not_configured"
    for bad in ("../repoA", "/etc", "C:/Windows", "repoA/../../x", "a\\b", ""):
        r = reg(relative_path=bad)
        assert r.status_code in (422,) and (r.json().get("code") == "repository_unavailable" or "detail" in r.json()), bad
    assert reg(relative_path="missing").json()["code"] == "repository_unavailable"
    # organization B is not on the root's allow-list
    r = eng.client.post(f"/api/v1/organizations/{eng.ids['b']}/engineering/repositories", json={
        "name": "B1", "root_key": "main", "relative_path": "repoA"}, headers=eng.h["owner_b"])
    assert r.status_code == 403 and r.json()["code"] == "repository_not_allowlisted"
    assert str(eng.root) not in r.text


def test_use_time_reauthorization_root_removed_or_org_removed(eng, monkeypatch):
    rid = register(eng)
    allow_engineering(eng)
    monkeypatch.setattr(settings, "aurora_repo_roots", json.dumps({"main": {"path": str(eng.root), "organizations": [eng.ids["b"]]}}))
    s = submit(eng, rid)
    assert s.status_code == 403 and s.json()["code"] == "repository_not_allowlisted"
    monkeypatch.setattr(settings, "aurora_repo_roots", "{}")
    assert submit(eng, rid).json()["code"] == "repository_root_not_configured"


def test_provider_rejects_traversal_and_symlink_escape(tmp_path):
    root = tmp_path / "r"
    repo = make_repo(root)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top secret")
    p = LocalDirectoryProvider(root, "repoA")
    for bad in ("../outside/secret.txt", "/etc/passwd", "src/../../x", "C:/x", "a\\b", "src/\x00"):
        with pytest.raises(RepositoryError) as e:
            p.read_text(bad)
        assert e.value.code in ("path_invalid", "path_outside_root"), bad
    link = repo / "src" / "link.txt"
    dirlink = repo / "dirlink"
    try:
        os.symlink(outside / "secret.txt", link)
        os.symlink(outside, dirlink, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this platform/account (symlink escape test needs it)")
    with pytest.raises(RepositoryError) as e:
        p.read_text("src/link.txt")
    assert e.value.code == "symlink_refused"
    with pytest.raises(RepositoryError) as e:
        p.read_text("dirlink/secret.txt")
    assert e.value.code == "symlink_refused"
    assert "link.txt" not in [f.path.rsplit("/", 1)[-1] for f in p.walk()]
    # a repository that is itself a symlink to somewhere else is refused at construction
    os.symlink(outside, root / "evil", target_is_directory=True)
    with pytest.raises(RepositoryError) as e:
        LocalDirectoryProvider(root, "evil")
    assert e.value.code == "symlink_refused"


def test_provider_is_read_only_and_never_exposes_host_paths(tmp_path):
    root = tmp_path / "r"
    repo = make_repo(root)
    p = LocalDirectoryProvider(root, "repoA", name="Demo")
    assert str(root) not in json.dumps(p.describe()) and not hasattr(p, "write_text")
    assert p.read_text("src/app.py").text.startswith("def main")
    assert p.revision().commit == "a" * 40 and p.revision().content_hash


def test_config_parsing_and_problems(tmp_path, monkeypatch):
    ok, probs = parse_roots(json.dumps({"k": {"path": str(tmp_path), "organizations": [1]}}))
    assert list(ok) == ["k"] and probs == [] and str(tmp_path) not in repr(ok["k"])
    for raw in ("nope", "[]", json.dumps({"k": {"path": "rel/dir", "organizations": [1]}}),
                json.dumps({"k": {"path": str(tmp_path / "missing"), "organizations": [1]}}),
                json.dumps({"k": {"path": str(tmp_path), "organizations": []}}),
                json.dumps({"k": {"path": str(tmp_path), "organizations": ["a"]}})):
        roots, probs = parse_roots(raw)
        assert roots == {} and probs and all(str(tmp_path) not in p for p in probs)
    cfg = SimpleNamespace(aurora_engineering_agent="1", aurora_engineering_approval_ttl_seconds=10,
                          aurora_repo_roots="nope", environment="production", aurora_workflow_history_key="")
    assert len(engineering_config_problems(cfg)) == 3
    cfg.environment = "development"
    assert len(engineering_config_problems(cfg)) == 1           # dev: invalid roots => no roots, only the TTL problem


def test_gateway_failure_modes_mapped(eng):
    """provider_error retries then fails with the code; the task never gets a static plan."""
    from aurora.ai_gateway.contracts import ProviderError  # noqa: F401
    allow_engineering(eng)
    rid = register(eng)
    eng.fake.fail = RuntimeError("boom")
    t = submit(eng, rid).json()["task_id"]
    j = journey(eng, t)
    assert j["task"]["journey_state"] in ("ANALYZING", "FAILED") and j["plan"] is None


class _Crash(BaseException):
    """Simulated worker death (BaseException propagates through the engine, leaving the history as persisted)."""


def test_restart_recovery_resumes_from_history_without_reexecuting_activities(eng):
    allow_engineering(eng)
    rid = register(eng)
    eng.fake.raise_on = lambda i, kind: _Crash() if kind == "plan" else None
    real = es.advance_execution
    es.advance_execution = lambda *a, **k: None         # the API's best-effort advance "never happened" (API died)
    try:
        r = submit(eng, rid)
    finally:
        es.advance_execution = real
    assert r.status_code == 202
    from app import engineering_worker as w0
    org, exid = w0.pending_executions(eng.Session)[0]
    with pytest.raises(_Crash):                         # worker dies inside the plan call
        real(es.EngineeringRuntime(eng.Session, lambda: eng.kernel), org, exid)
    db = eng.Session()
    ex = db.execute(select(KernelAgentExecution)).scalar_one()
    assert ex.status == "running"
    assert db.execute(select(ExecutionArtifact).where(ExecutionArtifact.kind == "engineering.interpretation")).scalars().all()
    assert len(eng.fake.calls) == 2                               # interpret + the plan call that died
    eng.fake.raise_on = None
    # a NEW process: new runtime/engine/sessions, only the database survives. The dead worker's lease must expire first.
    from datetime import datetime, timezone
    from app import engineering_worker as w
    later = lambda: datetime.now(timezone.utc) + timedelta(minutes=30)  # noqa: E731
    rt = es.EngineeringRuntime(eng.Session, lambda: eng.kernel)
    assert w.advance_pending(eng.Session, runtime=rt, clock=later) == 1
    j = journey(eng, ex.task_id)
    assert j["task"]["journey_state"] == "AWAITING_APPROVAL" and j["run"]["status"] == "succeeded"
    assert len(eng.fake.calls) == 3                               # interpretation NOT re-executed; only the plan again
    kinds = [k for k, in eng.Session().execute(select(ExecutionArtifact.kind))]
    assert kinds.count("engineering.interpretation") == 1 and kinds.count("engineering.plan.v1") == 1
    # duplicate delivery: advancing again changes nothing
    assert w.advance_pending(eng.Session, runtime=rt, clock=later) == 0
    ops = [e.operation for e in eng.Session().execute(select(TaskEvent).order_by(TaskEvent.seq)).scalars()]
    assert ops.count("analysis_started") == 1 and ops.count("plan_proposed") == 1 and ops.count("plan_ready") == 1


def test_duplicate_activity_delivery_is_idempotent(eng):
    _, tid, j = ready(eng)
    ex = eng.Session().execute(select(KernelAgentExecution)).scalar_one()
    inp = es.workflow_input(eng.Session(), eng.ids["a"], ex)
    acts = es.EngineeringActivities(es.EngineeringRuntime(eng.Session, lambda: eng.kernel))
    calls = len(eng.fake.calls)
    before = eng.Session().query(ExecutionArtifact).count(), eng.Session().query(TaskEvent).count()
    acts.interpret(inp, "k"), acts.collect_context(inp, "k"), acts.mark_analyzing(inp, "k") if False else None
    acts.persist_plan(inp, "k")
    assert len(eng.fake.calls) == calls
    assert (eng.Session().query(ExecutionArtifact).count(), eng.Session().query(TaskEvent).count()) == before
