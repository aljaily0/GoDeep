"""Phase 3: independent verifier (re-reads evidence, re-validates, checks approval binding and trace)."""
from __future__ import annotations

import copy

import pytest

from aurora.engineering.agent import classify_claims
from aurora.engineering.inspection import ContextCollector, InspectionPolicy, ToolCall
from aurora.engineering.plan_validation import plan_digest
from aurora.engineering.repository import LocalDirectoryProvider
from aurora.engineering.verifier import VERIFIER_ID, verify_execution_request, verify_plan
from test_engineering_plan_validation import good_plan
from test_engineering_repository import make_repo


@pytest.fixture
def env(tmp_path):
    root, repo = make_repo(tmp_path)
    prov = LocalDirectoryProvider(root, "repos/app")
    col = ContextCollector(prov, InspectionPolicy())
    col.baseline()
    r = col.run(ToolCall("read_file", {"path": "src/app.py", "start_line": 1, "end_line": 9}))
    eid = r.evidence_ids[0]
    plan = classify_claims(good_plan((eid,)), col)
    ev = {k: {"kind": v.kind, "path": v.path, "start_line": v.start_line, "end_line": v.end_line, "sha256": v.sha256}
          for k, v in col.evidence.items()}
    dig = {k: v.sha256 for k, v in col.evidence.items()}
    return prov, repo, col, plan, ev, dig, eid


def verify(env, plan=None, **kw):
    prov, _, col, p, ev, dig, _ = env
    args = dict(provider=prov, evidence=ev, excerpts_digest=dig, expected_revision=col.revision_info.label,
                tenant_id="t1", task_id=7)
    return verify_plan(plan or p, **(args | kw))


def codes(out):
    return {f["code"] for f in out.findings}


def test_pass_and_subject_digest(env):
    out = verify(env)
    assert out.verdict == "pass", out.findings
    assert out.subject_digest == plan_digest(env[3]) and out.verifier == VERIFIER_ID
    assert env[6] in out.evidence["checked"]


def test_changed_file_is_evidence_mismatch(env):
    (env[1] / "src" / "app.py").write_text("print('changed')\n" * 20)
    out = verify(env, expected_revision=None)
    assert out.verdict == "fail" and "evidence_mismatch" in codes(out)


def test_revision_changed(env):
    (env[1] / "README.md").write_text("new")
    out = verify(env, expected_revision=f"content:{env[2].revision_info.content_hash}")
    assert out.verdict == "fail" and "revision_changed" in codes(out)


def test_tampered_recorded_digest(env):
    dig = dict(env[5])
    dig[env[6]] = "0" * 64
    assert "evidence_mismatch" in codes(verify(env, excerpts_digest=dig))


def test_unknown_evidence_and_unsupported_claim(env):
    plan = copy.deepcopy(env[3])
    plan["claims"].append({"id": "C99", "type": "verified_repository_fact", "text": "x", "evidence_ids": ["E404"], "note": ""})
    out = verify(env, plan)
    assert out.verdict == "fail" and {"evidence_unknown", "claim_unsupported"} <= codes(out)


def test_fact_finding_without_evidence_fails(env):
    plan = copy.deepcopy(env[3])
    plan["findings"][0]["evidence_ids"] = []
    assert "claim_unsupported" in codes(verify(env, plan))


def test_invalid_plan_fails_via_revalidation(env):
    plan = copy.deepcopy(env[3])
    plan["steps"][0]["depends_on"] = ["S2"]
    out = verify(env, plan)
    assert out.verdict == "fail" and "validation:dependency_cycle" in codes(out)


def test_missing_file_is_unreadable_not_crash(env):
    (env[1] / "src" / "app.py").unlink()
    out = verify(env, expected_revision=None)
    assert out.verdict == "fail" and "evidence_unreadable" in codes(out)


def test_unexpected_exception_gives_error_verdict(env):
    class Boom:
        def revision(self):
            raise RuntimeError("x")
    out = verify(env, provider=Boom())
    assert out.verdict == "error"


# ---------------------------------------------------------------- execution request
def exec_fixture():
    plan = good_plan()
    d = plan_digest(plan)
    req = {"task_id": 7, "plan_version": 2, "plan_digest": d, "capabilities": ["repository.write_patch"],
           "status": "pending_execution_phase"}
    appr = {"status": "granted", "artifact_digest": d, "target_id": "7:v2", "decided_by": "42", "decided_by_kind": "user"}
    events = [{"operation": o} for o in ("created", "analysis_started", "plan_proposed", "plan_approved")]
    return req, plan, appr, events


def vex(req, plan, appr, events, producers=frozenset({"engineering-intelligence@1.0.0", "service:engineering-plan-verifier"})):
    return verify_execution_request(req, plan_doc=plan, approval=appr, events=events, producer_principals=set(producers))


def test_execution_request_happy_path():
    assert vex(*exec_fixture()).verdict == "pass"


@pytest.mark.parametrize("mut,code", [
    (lambda r, p, a, e: a.update(artifact_digest="x"), "approval_digest_mismatch"),
    (lambda r, p, a, e: r.update(plan_digest="x"), "plan_digest_mismatch"),
    (lambda r, p, a, e: a.update(target_id="7:v1"), "approval_target_mismatch"),
    (lambda r, p, a, e: a.update(status="pending"), "approval_not_granted"),
    (lambda r, p, a, e: a.update(decided_by_kind="agent"), "approver_not_human"),
    (lambda r, p, a, e: a.update(decided_by="service:engineering-plan-verifier"), "approver_not_human"),
    (lambda r, p, a, e: a.update(decided_by="engineering-intelligence@1.0.0"), "approver_is_producer"),
    (lambda r, p, a, e: e.pop(), "trace_incomplete"),
    (lambda r, p, a, e: e.reverse(), "trace_out_of_order"),
    (lambda r, p, a, e: r.update(capabilities=["build.run"]), "capability_not_in_plan"),
    (lambda r, p, a, e: (p["steps"][0]["required_capabilities"].append("deploy"), r.update(capabilities=["deploy"],
                                                                                         plan_digest=plan_digest(p)),
                         a.update(artifact_digest=plan_digest(p))), "capability_forbidden"),
])
def test_execution_request_failures(mut, code):
    req, plan, appr, events = exec_fixture()
    mut(req, plan, appr, events)
    out = vex(req, plan, appr, events)
    assert out.verdict == "fail" and code in codes(out)
