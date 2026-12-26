"""Phase 3 Engineering Intelligence: end-to-end flow on the API (MOCKED AI provider behind the real AI Gateway)."""
import dataclasses
import json

from app import engineering_api
from app.config import settings
from tests.engineering_helpers import usage_rows

from sqlalchemy import select

from aurora.engineering.agent import AGENT_REF
from app.models import (EnterpriseApproval, ExecutionArtifact, KernelAgentExecution, TaskPlan, TaskStep, VerificationRecord)
from tests.engineering_helpers import sw, env, eng, ready, journey, submit, register, allow_engineering, tree_state, plan_doc, step, interp_doc  # noqa: F401


def ops(j):
    return [e["operation"] for e in j["events"]]


def digest_of(j):
    return j["plan"]["plan_digest"]


def approve(g, tid, j, who="manager_a", digest=None, version=None):
    return g.client.post(g.url(f"/tasks/{tid}/plans/{version or j['plan']['version']}/approve"),
                         json={"plan_digest": digest or digest_of(j), "reason": "looks right"}, headers=g.h[who])


def exec_req(g, tid, j, key="exec-key-0001", who="admin_a", digest=None, version=None):
    return g.client.post(g.url(f"/tasks/{tid}/execution-requests"),
                         json={"plan_version": version or j["plan"]["version"], "plan_digest": digest or digest_of(j)},
                         headers={**g.h[who], "Idempotency-Key": key})


def test_happy_path_mocked_ai_end_to_end_and_read_only(eng):
    before = tree_state(eng.repo_dir)
    rid, tid, j = ready(eng)
    assert j["task"]["journey_state"] == "AWAITING_APPROVAL" and j["run"]["status"] == "succeeded"
    assert ops(j)[:3] == ["created", "analysis_started", "context_collected"] and "plan_proposed" in ops(j)
    assert j["plan"]["status"] == "validated" and j["plan"]["verification"]["verdict"] == "pass"
    assert j["interpretation"]["intent"] == "feature" and j["repository"]["revision"]["commit"] == "a" * 40
    kinds = {k for k, in eng.Session().execute(select(ExecutionArtifact.kind))}
    assert {"engineering.request", "engineering.interpretation", "engineering.context", "engineering.plan.v1",
            "engineering.validation.v1"} <= kinds
    # claims distinguish verified facts from downgraded hypotheses
    types = [c["type"] for c in j["plan"]["claims"]]
    assert "verified_repository_fact" in types and "unverified_hypothesis" in types and "recommendation" in types
    # gateway: agent principal, purpose, task id, trace id; exactly two model calls
    rows = usage_rows(eng.Session, eng.ids["a"])
    assert len(rows) == 2 and len(eng.fake.calls) == 2
    for r in rows:
        assert r.principal == f"agent:{AGENT_REF}" and r.purpose == "engineering_analysis" and r.task_id == tid
        assert r.agent_id == AGENT_REF and r.trace_id == j["run"]["trace_id"]
    # context: denied traversal + unknown tool recorded; no absolute path anywhere
    c = eng.client.get(eng.url(f"/tasks/{tid}/context"), headers=eng.h["owner_a"]).json()
    denials = {i["denial_code"] for i in c["invocations"] if not i["allowed"]}
    assert {"tool_args_invalid", "tool_unknown"} <= denials
    blob = json.dumps(j) + json.dumps(c) + eng.client.get(eng.url(f"/tasks/{tid}/plans/1"), headers=eng.h["owner_a"]).text
    assert str(eng.tmp) not in blob and str(eng.root) not in blob and str(eng.tmp).replace("\\", "/") not in blob
    # plan rows + steps persisted with details; plan digest equals the artifact digest
    db = eng.Session()
    plan = db.execute(select(TaskPlan)).scalar_one()
    assert plan.source == "engineering_agent" and json.loads(plan.details)["objective"] == "Add greeting"
    steps = db.execute(select(TaskStep).order_by(TaskStep.position)).scalars().all()
    assert len(steps) == 2 and json.loads(steps[1].details)["required_capabilities"] == ["repository.write_patch"]
    # READ-ONLY guarantee: repository tree (content + mtimes) identical after a full run
    assert tree_state(eng.repo_dir) == before


def test_gateway_denied_when_tenant_policy_does_not_allow_purpose(eng):
    # engineering_analysis is LOCAL-ONLY: the only model here is EXTERNAL, so (with or without a policy) it is never used
    eng.fake.desc = dataclasses.replace(eng.fake.desc, location="external")
    rid = register(eng)                                   # no policy: default deny
    r = submit(eng, rid)
    j = journey(eng, r.json()["task_id"])
    assert j["task"]["journey_state"] == "FAILED" and j["run"]["status"] == "blocked"
    assert j["run"]["error_code"] in ("no_authorized_provider", "purpose_not_allowed", "ai_not_authorized") or j["run"]["error_code"]
    assert eng.fake.calls == [] and j["plan"] is None


def test_agent_disabled_is_refused_503(eng, monkeypatch):
    allow_engineering(eng)
    rid = register(eng)
    monkeypatch.setattr(settings, "aurora_engineering_agent", "0")
    r = submit(eng, rid)
    assert r.status_code == 503 and r.json()["code"] == "engineering_agent_disabled"


def test_invalid_model_output_fails_task_without_plan(eng):
    eng.fake.interp = "this is not json"
    _, tid, j = ready(eng)
    assert j["task"]["journey_state"] == "FAILED" and j["plan"] is None
    assert j["run"]["status"] in ("failed", "blocked") and j["run"]["error_code"]
    assert eng.Session().execute(select(TaskPlan)).first() is None


def test_plan_validation_failure_dependency_cycle_persists_invalid_plan_and_fails(eng):
    eng.fake.plan = plan_doc(steps=[step(1, ["S2"]), step(2, ["S1"])])
    _, tid, j = ready(eng)
    assert j["task"]["journey_state"] == "FAILED" and j["run"]["error_code"] == "plan_validation_failed"
    assert j["plan"]["status"] == "invalid" and not j["plan"]["validation"]["valid"]
    assert "dependency_cycle" in {i["code"] for i in j["plan"]["validation"]["issues"]}
    assert len(eng.fake.calls) == 3                       # interpret + plan + one re-plan with validator feedback
    assert j["plan"]["version"] == 2


def test_plan_validation_rules_forbidden_capability_missing_acceptance_uncovered_requirement(eng):
    allow_engineering(eng)
    rid = register(eng)
    cases = ((dict(steps=[step(1, caps=("shell.exec",))]), "capability_forbidden"),
             (dict(acceptance_criteria=[]), "field_empty"),
             (dict(steps=[step(1, requirement_ids=[])], acceptance_criteria=[
                 {"id": "A1", "text": "x", "requirement_ids": []}]), "requirement_uncovered"),
             (dict(resource_estimate={"complexity": "large", "estimated_files_changed": 450}),
              "resource_limit_exceeded"))
    for over, code in cases:
        eng.fake.plan = plan_doc(**over)
        engineering_api.reset_rate_limits()
        t = submit(eng, rid).json()["task_id"]
        jj = journey(eng, t)
        assert code in {i["code"] for i in jj["plan"]["validation"]["issues"]}, (code, jj["plan"]["validation"])
        assert jj["task"]["journey_state"] == "FAILED"


def test_approval_binding_and_execution_request_never_executes(eng):
    _, tid, j = ready(eng)
    calls = len(eng.fake.calls)
    bad = approve(eng, tid, j, digest="0" * 64)
    assert bad.status_code == 409 and bad.json()["code"] == "plan_digest_mismatch"
    assert approve(eng, tid, j, version=9).status_code == 404
    assert approve(eng, tid, j, who="viewer_a").status_code == 403                  # unauthorised role
    me = approve(eng, tid, j, who="admin_a")                                       # creator reviewing own task
    assert me.status_code == 403 and me.json()["code"] == "self_review_forbidden"
    ok = approve(eng, tid, j)
    assert ok.status_code == 200 and ok.json()["task"]["journey_state"] == "APPROVED"
    assert approve(eng, tid, j).status_code == 409
    a = eng.Session().execute(select(EnterpriseApproval)).scalar_one()
    assert a.operation == "engineering.plan.execute" and a.target_id == f"{tid}:v1" and a.artifact_digest == digest_of(j)
    # the generic consume endpoint refuses the reserved operation
    r = eng.client.post(f"/api/v1/organizations/{eng.ids['a']}/approvals/{a.id}/consume", json={
        "operation": a.operation, "target_type": a.target_type, "target_id": a.target_id,
        "artifact_digest": "sha256:" + a.artifact_digest, "policy_version": a.policy_version, "reason": "x"}, headers=eng.h["admin_a"])
    assert r.status_code == 403 and r.json()["code"] == "operation_reserved"
    # execution request: key required, stale/wrong digest refused, success persists, replay idempotent
    assert eng.client.post(eng.url(f"/tasks/{tid}/execution-requests"), json={"plan_version": 1, "plan_digest": digest_of(j)},
                           headers=eng.h["admin_a"]).status_code == 428
    assert exec_req(eng, tid, j, digest="1" * 64).status_code == 409
    assert exec_req(eng, tid, j, version=2).status_code == 409
    r1 = exec_req(eng, tid, j)
    assert r1.status_code == 201 and r1.json()["status"] == "pending_execution_phase"
    assert "repository.write_patch" in r1.json()["capabilities"] and r1.json()["constraints"]["shell_access"] is False
    r2 = exec_req(eng, tid, j)
    assert r2.status_code == 201 and r2.headers.get("Idempotent-Replay") == "true" and r2.json() == r1.json()
    r3 = exec_req(eng, tid, j, key="exec-key-0002")                                 # consumed approval cannot be reused
    assert r3.status_code == 409 and r3.json()["code"] == "approval_already_consumed"
    got = eng.client.get(eng.url(f"/tasks/{tid}/execution-request"), headers=eng.h["viewer_a"])
    assert got.status_code == 200 and got.json()["plan_digest"] == digest_of(j)
    jj = journey(eng, tid)
    assert jj["task"]["journey_state"] == "APPROVED" and "execution_requested" in ops(jj)   # not executed
    kinds = [k for k, in eng.Session().execute(select(ExecutionArtifact.kind))]
    assert kinds.count("engineering.execution_request") == 1 and len(eng.fake.calls) == calls
    v = eng.Session().execute(select(VerificationRecord).where(
        VerificationRecord.verifier_kind == "engineering_execution_request")).scalars().all()
    assert len(v) == 1 and v[0].verdict == "pass"


def test_expired_approval_is_refused_on_execution_request(eng):
    _, tid, j = ready(eng)
    assert approve(eng, tid, j).status_code == 200
    db = eng.Session()
    a = db.execute(select(EnterpriseApproval)).scalar_one()
    from datetime import timedelta
    from app.models import now_utc
    a.expires_at = now_utc() - timedelta(seconds=5)
    db.commit()
    r = exec_req(eng, tid, j)
    assert r.status_code == 409 and r.json()["code"] == "approval_expired"


def test_request_changes_revokes_approval_and_new_version_needs_new_approval(eng):
    _, tid, j = ready(eng)
    assert approve(eng, tid, j).status_code == 200
    d1 = digest_of(j)
    eng.fake.plan = plan_doc(objective="Add greeting v2")
    r = eng.client.post(eng.url(f"/tasks/{tid}/plans/1/request-changes"), json={"feedback": "add docs"}, headers=eng.h["manager_a"])
    assert r.status_code == 202 and len(r.json()["revoked_approvals"]) == 1
    j2 = journey(eng, tid)
    assert j2["task"]["journey_state"] == "AWAITING_APPROVAL" and j2["plan"]["version"] == 2
    db = eng.Session()
    statuses = {a.target_id: a.status for a in db.execute(select(EnterpriseApproval)).scalars()}
    assert statuses == {f"{tid}:v1": "revoked"}
    assert db.execute(select(TaskPlan).where(TaskPlan.version == 1)).scalar_one().status == "changes_requested"
    assert exec_req(eng, tid, j2, version=1, digest=d1).status_code == 409          # old version: not approved/stale
    assert approve(eng, tid, j2, version=1, digest=d1).status_code == 409           # stale version
    assert approve(eng, tid, j2).status_code == 200
    assert exec_req(eng, tid, j2, key="exec-key-0009").status_code == 201


def test_reject_and_reanalyze_after_failure(eng):
    _, tid, j = ready(eng)
    rj = eng.client.post(eng.url(f"/tasks/{tid}/plans/1/reject"), json={"reason": "not wanted"}, headers=eng.h["manager_a"])
    assert rj.status_code == 200 and rj.json()["task"]["journey_state"] == "REJECTED"
    eng.fake.interp = "garbage"
    rid = eng.client.get(eng.url("/repositories"), headers=eng.h["owner_a"]).json()["items"][0]["id"]
    t2 = submit(eng, rid).json()["task_id"]
    assert journey(eng, t2)["task"]["journey_state"] == "FAILED"
    eng.fake.interp = interp_doc()
    r = eng.client.post(eng.url(f"/tasks/{t2}/reanalyze"), json={"reason": "retry now"}, headers=eng.h["owner_a"])
    assert r.status_code == 202
    assert journey(eng, t2)["task"]["journey_state"] == "AWAITING_APPROVAL"
    assert eng.client.post(eng.url(f"/tasks/{t2}/reanalyze"), json={"reason": "again"}, headers=eng.h["owner_a"]).status_code == 409


def test_emergency_stop_halts_run_and_refuses_execution_request(eng):
    allow_engineering(eng)
    rid = register(eng)
    eng.kernel.memory_set_tenant_kill(eng.ids["a"], True, __import__("app.agent_kernel", fromlist=["x"]).mint_service_principal("t"), "stop")
    t = submit(eng, rid).json()["task_id"]
    j = journey(eng, t)
    assert j["task"]["journey_state"] == "FAILED" and j["run"]["error_code"] == "kill_switch_active" and eng.fake.calls == []
    # approved plan + later stop: execution request refused, nothing consumed
    eng.kernel.memory_set_tenant_kill(eng.ids["a"], False, __import__("app.agent_kernel", fromlist=["x"]).mint_service_principal("t"), "ok")
    _, tid, j = None, submit(eng, rid).json()["task_id"], None
    j = journey(eng, tid)
    assert approve(eng, tid, j).status_code == 200
    eng.kernel.memory_set_tenant_kill(eng.ids["a"], True, __import__("app.agent_kernel", fromlist=["x"]).mint_service_principal("t"), "stop")
    r = exec_req(eng, tid, j)
    assert r.status_code == 503 and r.json()["code"] == "kill_switch_active"
    assert eng.Session().execute(select(EnterpriseApproval)).scalar_one().consumed_at is None


def test_tenant_isolation_cross_tenant_is_404(eng):
    _, tid, j = ready(eng)
    b = f"/api/v1/organizations/{eng.ids['b']}/engineering"
    for path, method in ((f"/tasks/{tid}", "get"), (f"/tasks/{tid}/plans", "get"), (f"/tasks/{tid}/context", "get")):
        assert getattr(eng.client, method)(b + path, headers=eng.h["owner_b"]).status_code == 404
    r = eng.client.post(b + f"/tasks/{tid}/plans/1/approve", json={"plan_digest": digest_of(j), "reason": "abc"}, headers=eng.h["owner_b"])
    assert r.status_code == 404
    # a member of A addressing organization B is not a member there: 404
    assert eng.client.get(b + f"/tasks/{tid}", headers=eng.h["owner_a"]).status_code == 404
    assert eng.client.get(b + "/repositories", headers=eng.h["owner_b"]).json()["items"] == []


def test_request_rate_limit_and_idempotency_required(eng):
    allow_engineering(eng)
    rid = register(eng)
    assert eng.client.post(eng.url("/requests"), json={"repository_id": rid, "title": "ab", "request": "x" * 12},
                           headers=eng.h["admin_a"]).status_code == 428
    codes = [submit(eng, rid).status_code for _ in range(6)]
    assert codes[:5] == [202] * 5 and codes[5] == 429


def test_generic_task_routes_cannot_bypass_the_plan_approval(eng):
    """QA M1: the generic v1 approve/start routes must not move an engineering task forward."""
    _, tid, j = ready(eng)
    base = f"/api/v1/organizations/{eng.ids['a']}/tasks/{tid}"
    r = eng.client.post(f"{base}/approve", json={"reason": "bypass"}, headers=eng.h["owner_a"])
    assert r.status_code == 409 and r.json()["code"] == "engineering_task_governed"
    assert journey(eng, tid)["task"]["journey_state"] == "AWAITING_APPROVAL"
    assert approve(eng, tid, j).status_code == 200                              # the governed path still works
    r = eng.client.post(f"{base}/start", headers=eng.h["owner_a"])
    assert r.status_code == 409 and r.json()["code"] == "engineering_task_governed"
    assert journey(eng, tid)["task"]["journey_state"] == "APPROVED"
    # stopping stays available
    r = eng.client.post(f"{base}/cancel", json={"reason": "stop"}, headers=eng.h["owner_a"])
    assert r.status_code == 200 and r.json()["journey_state"] == "CANCELLED"


def test_generic_approval_api_cannot_create_or_block_engineering_approvals(eng):
    """QA M2: a member with tasks.create must not be able to plant an approval row for the plan."""
    _, tid, j = ready(eng)
    r = eng.client.post(f"/api/v1/organizations/{eng.ids['a']}/approvals", json={
        "operation": "engineering.plan.execute", "target_type": "task_plan", "target_id": f"{tid}:v1",
        "artifact_digest": "sha256:" + digest_of(j), "policy_version": "policy/v1"},
        headers={**eng.h["operator_a"], "Idempotency-Key": "plant-approval-0001"})
    assert r.status_code in (403, 409) and r.json()["code"] in ("operation_reserved", "policy_version_mismatch")
    if r.json()["code"] == "policy_version_mismatch":       # whatever the policy version, the prefix is refused first
        raise AssertionError("prefix must be checked before the policy version")
    assert approve(eng, tid, j).status_code == 200
    assert exec_req(eng, tid, j).status_code == 201
