"""Phase 4+5 kernel: independent result verifier (fake docker for logic; REAL Docker opt-in via AURORA_RUN_DOCKER_TESTS=1)."""
from __future__ import annotations

import pytest

from aurora.engineering.execution import (RESULT_VERIFIER_PRINCIPAL, VerifierRefused, ExecutionCancelled, get_profile,
                                          run_checks, verify_result)
from test_engineering_execution_runner import (AWS, BAD_OUT, CALC, CALC_FIXED, FIX, OK_OUT, PLAN, PROFILE, UT, FakeDocker,
                                               docker, make_proposal, make_ws)

PRODUCER = "agent:engineering-codegen"


def produce(tmp_path, fd=None, changes=FIX, files=None, **kw):
    ws = make_ws(tmp_path, files)
    prop = make_proposal(ws, changes)
    out = run_checks(workspace=ws, proposal=prop, plan_doc=PLAN, profile=PROFILE, tenant_id="t1", task_id=1,
                     execution_id="e1", command_runner=fd or FakeDocker(), static_analysis=False)
    return ws, prop, out


def verify(ws, prop, out, fd=None, **kw):
    args = dict(base_checkout=ws.checkout, diff=prop.diff, claimed_diff_sha256=prop.diff_sha256,
                base_tree_digest=ws.base_tree_digest, plan_doc=PLAN, profile=PROFILE, checks=None,
                execution_id="e1", producer_principals=(PRODUCER,), command_runner=fd or FakeDocker())
    args.update(kw)
    if args["checks"] is None:
        args["checks"] = out.to_dict()
    return verify_result(**args)


def codes(v, sev="error"):
    return {f["code"] for f in v.findings if f["severity"] == sev}


def test_independent_pass_uses_separate_containers_and_records_evidence(tmp_path):
    ws, prop, out = produce(tmp_path)
    fd = FakeDocker()
    v = verify(ws, prop, out, fd)
    assert v.verdict == "pass" and not codes(v) and v.verifier == "aurora.engineering.result_verifier/1"
    names = fd.names()
    assert len(names) == 2 and all("-verify-" in n for n in names) and not set(names) & set(out.containers)
    assert v.evidence["diff_sha256"] == prop.diff_sha256 and v.evidence["patched_tree_digest"] == out.patched_tree_digest
    assert v.evidence["tests_counts"]["ran"] == 1 and v.evidence["containers"] == names
    assert v.to_dict()["verdict"] == "pass" and v.verified_at.endswith("+00:00")


def test_refuses_agent_principals_and_non_independent_principals(tmp_path):
    ws, prop, out = produce(tmp_path)
    for p in ("agent:engineering-codegen", "agent:x", "Agent : y", "agent-z"):
        with pytest.raises(VerifierRefused) as ei:
            verify(ws, prop, out, principal=p)
        assert ei.value.code == "verifier_is_agent"
    with pytest.raises(VerifierRefused) as ei:
        verify(ws, prop, out, principal=RESULT_VERIFIER_PRINCIPAL, producer_principals=("service:engineering-result-verifier",))
    assert ei.value.code == "verifier_not_independent"
    with pytest.raises(VerifierRefused):
        verify(ws, prop, out, principal="service:SWE-Verifier", producer_principals=("service:swe-verifier",))


def test_docker_unavailable_is_inconclusive_never_pass(tmp_path):
    ws, prop, out = produce(tmp_path)
    v = verify(ws, prop, out, FakeDocker(image_ok=False))
    assert v.verdict == "inconclusive" and "sandbox_unavailable" in codes(v, "warning") and not codes(v)


def test_verifier_cannot_pass_when_checks_were_unavailable_or_denied(tmp_path):
    ws, prop, out = produce(tmp_path, FakeDocker(image_ok=False))
    assert not out.allowed
    v = verify(ws, prop, out)
    assert v.verdict == "fail" and "checks_not_allowed" in codes(v)


def test_tests_that_fail_on_reverification_fail_and_expose_a_false_claim(tmp_path):
    ws, prop, out = produce(tmp_path)                                   # producer claims tests passed
    v = verify(ws, prop, out, FakeDocker(test_rc=1, test_out=BAD_OUT))
    assert v.verdict == "fail" and {"tests_failed", "claim_mismatch"} <= codes(v)


def test_test_count_claim_mismatch_is_detected(tmp_path):
    ws, prop, out = produce(tmp_path)
    v = verify(ws, prop, out, FakeDocker(test_out="Ran 9 tests in 1s\n\nOK\n"))
    assert v.verdict == "fail" and "claim_mismatch" in codes(v)


def test_build_failure_on_reverification_fails(tmp_path):
    ws, prop, out = produce(tmp_path)
    v = verify(ws, prop, out, FakeDocker(build_rc=1))
    assert v.verdict == "fail" and "build_failed" in codes(v)


def test_digest_tampering_is_detected(tmp_path):
    ws, prop, out = produce(tmp_path)
    v = verify(ws, prop, out, claimed_diff_sha256="sha256:" + "0" * 64)
    assert v.verdict == "fail" and "digest_mismatch" in codes(v)
    tampered = prop.diff.replace("a + b", "a * b")
    v = verify(ws, prop, out, diff=tampered, claimed_diff_sha256=prop.diff_sha256)
    assert v.verdict == "fail" and "digest_mismatch" in codes(v)


def test_diff_that_cannot_apply_or_base_drift_fails(tmp_path):
    ws, prop, out = produce(tmp_path)
    (ws.checkout / "calc.py").write_text(CALC + "# drift\n")
    v = verify(ws, prop, out)
    assert v.verdict == "fail" and {"base_changed", "patch_does_not_apply"} <= codes(v)


def test_secret_and_out_of_plan_changes_are_found_independently(tmp_path):
    files = {"calc.py": CALC, "test_calc.py": UT, "other.py": "x = 1\n"}
    ws = make_ws(tmp_path, files)
    prop = make_proposal(ws, [{"path": "calc.py", "action": "modify", "content": CALC_FIXED + f"K = '{AWS}'\n"},
                              {"path": "other.py", "action": "modify", "content": "x = 2\n"}])
    # forge a green checks outcome: the verifier must still catch both
    forged = {"diff_sha256": prop.diff_sha256, "proposal_digest": prop.digest(), "patched_tree_digest": None,
              "gate": {"allowed": True}, "tests": {"status": "passed", "details": {"counts": {"ran": 1}}},
              "build": {"status": "passed"}, "containers": []}
    v = verify(ws, prop, None, checks=forged)
    assert v.verdict == "fail" and {"secret_detected", "scope_violation"} <= codes(v)
    assert AWS not in str(v.to_dict())


def test_claimed_patched_tree_digest_must_match(tmp_path):
    ws, prop, out = produce(tmp_path)
    c = out.to_dict()
    c["patched_tree_digest"] = "sha256:" + "1" * 64
    v = verify(ws, prop, out, checks=c)
    assert v.verdict == "fail" and "claim_mismatch" in codes(v)


def test_cancel_before_start_raises(tmp_path):
    ws, prop, out = produce(tmp_path)
    fd = FakeDocker()
    with pytest.raises(ExecutionCancelled):
        verify(ws, prop, out, fd, cancel_check=lambda: True)
    assert fd.cmds == []


def test_verifier_leaves_the_base_checkout_untouched(tmp_path):
    from aurora.swe_patch import tree_digest
    ws, prop, out = produce(tmp_path)
    verify(ws, prop, out)
    assert tree_digest(ws.checkout) == ws.base_tree_digest


@docker
def test_real_docker_end_to_end_produce_then_independently_verify(tmp_path):
    ws = make_ws(tmp_path)
    prop = make_proposal(ws, FIX)
    out = run_checks(workspace=ws, proposal=prop, plan_doc=PLAN, profile=PROFILE, tenant_id="t1", task_id=1,
                     execution_id="e1", static_analysis=False)
    assert out.allowed
    v = verify_result(base_checkout=ws.checkout, diff=prop.diff, claimed_diff_sha256=prop.diff_sha256,
                      base_tree_digest=ws.base_tree_digest, plan_doc=PLAN, profile=PROFILE, checks=out.to_dict(),
                      execution_id="e1", producer_principals=(PRODUCER,))
    assert v.verdict == "pass", v.findings
    assert not set(out.containers) & set(v.evidence["containers"])


@docker
def test_real_docker_false_claim_is_caught(tmp_path):
    ws = make_ws(tmp_path)
    prop = make_proposal(ws, [{"path": "calc.py", "action": "modify", "content": CALC + "# no fix\n"}])
    forged = {"diff_sha256": prop.diff_sha256, "proposal_digest": prop.digest(), "gate": {"allowed": True},
              "tests": {"status": "passed", "details": {}}, "build": {"status": "passed"}, "containers": []}
    v = verify_result(base_checkout=ws.checkout, diff=prop.diff, claimed_diff_sha256=prop.diff_sha256,
                      base_tree_digest=ws.base_tree_digest, plan_doc=PLAN, profile=PROFILE, checks=forged,
                      execution_id="e1", producer_principals=(PRODUCER,))
    assert v.verdict == "fail" and {"tests_failed", "claim_mismatch"} <= codes(v)
