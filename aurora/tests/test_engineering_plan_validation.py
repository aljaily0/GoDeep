"""Phase 3: deterministic plan validation (model-free)."""
from __future__ import annotations

import copy

import pytest

from aurora.engineering.plan_validation import PlanLimits, plan_digest, validate_plan
from aurora.engineering.schemas import ENGINEERING_PLAN_DOC_VERSION


def step(i, deps=(), caps=("repository.read",), risk="low", crit=("tests pass",), reqs=("R1",), perms=("repository.read",)):
    return {"id": f"S{i}", "title": "t", "description": "d", "expected_result": "e", "required_inputs": [],
            "required_permissions": list(perms), "required_capabilities": list(caps), "depends_on": list(deps),
            "risk_level": risk, "verification_criteria": list(crit), "requirement_ids": list(reqs)}


def good_plan(evidence=("E1",)):
    return {"doc_version": ENGINEERING_PLAN_DOC_VERSION, "intent": "feature",
            "requirements": [{"id": "R1", "text": "do it", "source": "user"}],
            "objective": "Add feature", "findings": [{"statement": "app exists", "evidence_ids": list(evidence), "kind": "fact"}],
            "assumptions": ["a"], "recommendations": ["r"],
            "affected_components": [{"name": "app", "paths": ["src/app.py"], "evidence_ids": list(evidence)}],
            "proposed_changes": [{"description": "edit", "paths": ["src/app.py"], "change_type": "modify"}],
            "steps": [step(1), step(2, deps=("S1",), caps=("repository.write_patch",), perms=("repository.write",))],
            "risks": [{"description": "x", "severity": "low", "mitigation": "m"}], "security_implications": ["none"],
            "resource_estimate": {"complexity": "small", "estimated_files_changed": 1},
            "acceptance_criteria": [{"id": "A1", "text": "works", "requirement_ids": ["R1"]}],
            "verification_strategy": ["run tests later"], "rollback_considerations": ["revert"],
            "claims": []}


def run(plan, **kw):
    args = dict(expected_tenant="t1", expected_task_id=7, plan_tenant="t1", plan_task_id=7, known_evidence_ids={"E1"})
    return validate_plan(plan, **(args | kw))


def codes(rep, sev="error"):
    return {i.code for i in rep.issues if i.severity == sev}


def test_valid_plan_with_execution_capability_warning():
    rep = run(good_plan())
    assert rep.valid and not codes(rep) and "requires_execution_phase" in codes(rep, "warning")
    assert rep.plan_digest == plan_digest(good_plan()) and rep.to_dict()["valid"] is True


def test_digest_is_canonical_and_sensitive():
    p = good_plan()
    q = {k: p[k] for k in reversed(list(p))}
    assert plan_digest(p) == plan_digest(q)
    q["objective"] = "other"
    assert plan_digest(p) != plan_digest(q)


def mutate(fn):
    p = copy.deepcopy(good_plan())
    fn(p)
    return p


@pytest.mark.parametrize("fn,code", [
    (lambda p: p["steps"].__setitem__(0, step(1, deps=("S2",))), "dependency_cycle"),
    (lambda p: p["steps"][0]["depends_on"].append("S1"), "self_dependency"),
    (lambda p: p["steps"][0]["depends_on"].append("S9"), "dependency_unknown"),
    (lambda p: p["steps"].append(step(1)), "duplicate_step_id"),
    (lambda p: p.update(acceptance_criteria=[]), "field_empty"),
    (lambda p: p.update(verification_strategy=[]), "field_empty"),
    (lambda p: p.update(objective="  "), "field_empty"),
    (lambda p: p["steps"][0].update(verification_criteria=[]), "verification_coverage_missing"),
    (lambda p: p["steps"][0].update(verification_criteria=[], risk_level="high"), "high_risk_unverified"),
    (lambda p: p["steps"][0]["required_capabilities"].append("shell.exec"), "capability_forbidden"),
    (lambda p: p["steps"][0]["required_capabilities"].append("git.merge"), "capability_forbidden"),
    (lambda p: p["steps"][0]["required_capabilities"].append("teleport"), "capability_unknown"),
    (lambda p: p["steps"][0]["required_permissions"].append("root"), "permission_unknown"),
    (lambda p: p["resource_estimate"].update(estimated_files_changed=201), "resource_limit_exceeded"),
    (lambda p: p["steps"][0].update(depends_on=["S2"] * 11), "resource_limit_exceeded"),
    (lambda p: p["requirements"].append({"id": "R2", "text": "more", "source": "inferred"}), "requirement_uncovered"),
    (lambda p: p["acceptance_criteria"][0]["requirement_ids"].append("R9"), "requirement_unknown"),
    (lambda p: p["steps"][0]["requirement_ids"].append("R9"), "requirement_unknown"),
    (lambda p: p["proposed_changes"][0]["paths"].append("../etc/passwd"), "path_invalid"),
    (lambda p: p["affected_components"][0]["paths"].append("/abs/x"), "path_invalid"),
    (lambda p: p.update(doc_version="x"), "doc_version_invalid"),
    (lambda p: p.pop("risks"), "schema_invalid"),
    (lambda p: p.update(surprise=1), "schema_invalid"),
    (lambda p: p["steps"][0].update(risk_level="extreme"), "schema_invalid"),
    (lambda p: p.pop("requirements"), "requirements_missing"),
])
def test_invalid_plans(fn, code):
    rep = run(mutate(fn))
    assert not rep.valid and code in codes(rep)


def test_step_limit():
    p = mutate(lambda p: p["steps"].extend(step(i, reqs=()) for i in range(3, 6)))
    assert "resource_limit_exceeded" in codes(run(p, limits=PlanLimits(max_steps=3)))


def test_tenant_and_task_mismatch():
    assert "tenant_mismatch" in codes(run(good_plan(), plan_tenant="t2"))
    assert "task_mismatch" in codes(run(good_plan(), plan_task_id=8))


def test_unknown_evidence_is_warning_and_protected_path_warning():
    rep = run(good_plan(evidence=("E9",)))
    assert rep.valid and "evidence_unknown" in codes(rep, "warning")
    rep = run(mutate(lambda p: p["proposed_changes"][0]["paths"].append(".github/workflows/ci.yml")))
    assert rep.valid and "path_protected" in codes(rep, "warning")


def test_unverified_component_flag_does_not_break_schema():
    p = mutate(lambda p: p["affected_components"][0].update(unverified=True))
    assert run(p).valid
