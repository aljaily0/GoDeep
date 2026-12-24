"""Pure unit checks for Phase 4+5 (no database, no docker): stage derivation, stable failure codes, configuration problems,
gateway purpose registration and the lifecycle table."""
import json
from types import SimpleNamespace

import pytest

from app import ai_gateway_service as gw
from app import engineering_execution_service as exe
from app import engineering_journey as jny
from app import task_lifecycle as lc
from app.config import Settings, engineering_config_problems


def task(state):
    return SimpleNamespace(journey_state=state)


def ex(status):
    return SimpleNamespace(status=status)


@pytest.mark.parametrize("state,execution,wf,stage", [
    (lc.CREATED, None, None, "request_created"),
    (lc.ANALYZING, None, "eng.collect_context", "context_collection"),
    (lc.ANALYZING, None, "eng.interpret", "analyzing"),
    (lc.PLANNING, None, "eng.verify_plan", "plan_validation"),
    (lc.PLANNING, None, "eng.plan", "planning"),
    (lc.AWAITING_APPROVAL, None, None, "awaiting_approval"),
    (lc.APPROVED, None, None, "approved"),
    (lc.APPROVED, ex("running"), "queued", "execution_queued"),
    (lc.EXECUTING, ex("running"), "exe.generate", "executing"),
    (lc.EXECUTING, ex("running"), "exe.build_test", "build_and_test"),
    (lc.VERIFYING, ex("running"), "exe.verify", "independent_verification"),
    (lc.VERIFYING, ex("succeeded"), None, "awaiting_review"),
    (lc.COMPLETED, ex("succeeded"), None, "completed"),
    (lc.REJECTED, ex("succeeded"), None, "rejected"),
    (lc.FAILED, ex("failed"), None, "failed"),
    (lc.CANCELLED, ex("cancelled"), None, "cancelled"),
])
def test_stage_for(state, execution, wf, stage):
    assert jny.stage_for(task(state), None, execution, wf) == stage
    assert stage in jny.STAGES


def test_every_stage_has_a_rail_or_terminal_slot():
    assert len(jny.STAGES) == 16 and set(jny._TERMINAL) <= set(jny.STAGES)


@pytest.mark.parametrize("engine,remembered,code", [
    ("budget_exceeded", None, "budget_exceeded"),
    ("NonRetryableError", "scope_violation", "scope_violation"),
    ("attempts_exhausted", "sandbox_unavailable", "sandbox_unavailable"),
    (None, None, "execution_failed"),
])
def test_pick_code(engine, remembered, code):
    assert exe.pick_code(engine, remembered) == code


def test_lifecycle_allows_review_stop_transitions_and_guards_the_generic_routes():
    assert {lc.REJECTED, lc.CANCELLED, lc.COMPLETED, lc.FAILED} <= lc.TRANSITIONS[lc.VERIFYING]
    for op in ("execution_started", "verification_started", "execution_failed", "execution_cancelled",
               "result_accepted", "result_rejected"):
        assert op in lc.ENGINEERING_OPERATIONS


def test_codegen_purpose_is_local_only_and_task_scoped():
    spec = gw.PURPOSES["engineering_codegen"]
    assert spec.task_scoped and "engineering_codegen" not in gw.EXTERNAL_PURPOSES
    assert {"engineering_analysis", "engineering_codegen"} <= set(gw.LOCAL_ONLY_PURPOSES) and "public_knowledge" not in gw.LOCAL_ONLY_PURPOSES and not set(gw.LOCAL_ONLY_PURPOSES) & set(gw.EXTERNAL_PURPOSES)


def test_codegen_manifest_identity():
    m = exe.build_codegen_manifest()
    assert m.id == "engineering-codegen"


def cfg(**kw):
    return Settings(**{"aurora_engineering_executor": "1", **kw})


def test_executor_config_problems(tmp_path):
    assert engineering_config_problems(cfg(aurora_engineering_executor="2"))
    p = engineering_config_problems(cfg(aurora_engineering_workspace_root=""))
    assert any("WORKSPACE_ROOT" in x for x in p)
    repo = tmp_path / "repos"
    repo.mkdir()
    inside = repo / "ws"
    inside.mkdir()
    p = engineering_config_problems(cfg(aurora_repo_roots=json.dumps({"main": {"path": str(repo), "organizations": [1]}}), aurora_engineering_workspace_root=str(inside)))
    assert any("disjoint" in x for x in p) and not any(str(tmp_path) in x for x in p)
    outside = tmp_path / "ws2"
    outside.mkdir()
    ok = engineering_config_problems(cfg(aurora_repo_roots=json.dumps({"main": {"path": str(repo), "organizations": [1]}}), aurora_engineering_workspace_root=str(outside)))
    assert not any("WORKSPACE_ROOT" in x for x in ok)


def test_timeout_ceilings_per_purpose_and_config_bounds():
    assert gw.PURPOSES["engineering_codegen"].max_timeout_seconds == 600.0
    assert gw.PURPOSES["engineering_codegen"].retry_on_timeout is False
    assert all(s.max_timeout_seconds == 300.0 for k, s in gw.PURPOSES.items() if k != "engineering_codegen")
    assert Settings().aurora_ai_codegen_timeout_seconds == 300 and Settings().aurora_ai_local_timeout_seconds == 300
    from app.config import ai_gateway_config_problems
    for v, bad in ((30, False), (300, False), (600, False), (29, True), (601, True), (0, True)):
        probs = ai_gateway_config_problems(cfg(aurora_ai_codegen_timeout_seconds=v))
        assert any("CODEGEN_TIMEOUT" in x for x in probs) is bad, (v, probs)
    # the general local timeout keeps its 300 s ceiling
    assert any("LOCAL_TIMEOUT" in x for x in ai_gateway_config_problems(cfg(aurora_ai_local_timeout_seconds=301)))
