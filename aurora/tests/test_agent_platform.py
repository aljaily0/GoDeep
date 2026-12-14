import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from aurora.agent_contract import (
    AgentExecutionContext, AgentManifest, AgentRequest, AgentResult, AgentState, AutonomyLevel,
    EventType, ExecutionLimits, IllegalTransitionError, ResultStatus, check_transition,
    LEGAL_TRANSITIONS,
)
from aurora.execution_guard import (
    BudgetExceeded, DepthExceeded, ExecutionGuard, ListEventSink, SelfApprovalError,
    ToolNotAllowed, approve_result,
)
from aurora.platform_registry import (
    AutonomyGrantError, ManifestRegistry, NotExecutableError, SeparationOfDutiesError,
    load_catalog_manifests,
)

CATALOG = Path(__file__).resolve().parents[1] / "agent_catalog.json"


def manifest(**kw):
    base = dict(id="demo", name="Demo", version="1.0.0", domain="engineering",
                tool_permissions=["read_file", "run_tests"])
    base.update(kw)
    return AgentManifest(**base)


def ctx(**kw):
    base = dict(tenant_id="t1", project_id="p1", task_id="k1", trace_id="tr1", sandbox_id="s1",
                policy_version="policy/v1", agent_version="1.0.0", model_version="m1",
                allowed_tools=["read_file"], limits=ExecutionLimits(max_steps=3, max_depth=2,
                                                                    cost_budget=1.0))
    base.update(kw)
    return AgentExecutionContext(**base)


def req(**kw):
    c = kw.pop("context", None) or ctx()
    return AgentRequest(agent_id="demo", requested_by="user:alice", context=c, **kw)


def active_registry(m=None):
    reg = ManifestRegistry()
    m = m or manifest()
    reg.register(m, "user:alice")
    reg.validate(m.id, m.version, "user:v")
    reg.approve(m.id, m.version, "user:bob")
    reg.activate(m.id, m.version, "user:bob")
    return reg


class Rt:
    def __init__(self, fn):
        self.fn = fn

    def execute(self, request, session):
        return self.fn(session) or {}


# --- contract validation ---
def test_missing_tenant_id_rejected():
    d = ctx().model_dump()
    del d["tenant_id"]
    with pytest.raises(ValidationError):
        AgentExecutionContext(**d)
    with pytest.raises(ValidationError):
        ctx(tenant_id="")


def test_schema_version_and_extra_forbidden():
    assert ctx().schema_version == "aurora.agent-contract/v1"
    with pytest.raises(ValidationError):
        AgentExecutionContext(**{**ctx().model_dump(), "schema_version": "v0"})
    with pytest.raises(ValidationError):
        manifest(bogus=1)


def test_manifest_defaults_cap_at_l2():
    m = manifest()
    assert m.max_autonomy_level == AutonomyLevel.L2 and m.autonomy_level == AutonomyLevel.L0


# --- lifecycle ---
def test_legal_transitions_full_path():
    s = AgentState.REGISTERED
    for t in (AgentState.VALIDATED, AgentState.APPROVED, AgentState.ACTIVE,
              AgentState.SUSPENDED, AgentState.ACTIVE, AgentState.DEPRECATED):
        s = check_transition(s, t)
    assert s == AgentState.DEPRECATED


@pytest.mark.parametrize("a,b", [
    (AgentState.REGISTERED, AgentState.ACTIVE), (AgentState.REGISTERED, AgentState.APPROVED),
    (AgentState.VALIDATED, AgentState.ACTIVE), (AgentState.DEPRECATED, AgentState.ACTIVE),
    (AgentState.ACTIVE, AgentState.APPROVED), (AgentState.SUSPENDED, AgentState.VALIDATED)])
def test_illegal_transitions(a, b):
    assert b not in LEGAL_TRANSITIONS[a]
    with pytest.raises(IllegalTransitionError):
        check_transition(a, b)


def test_registry_rejects_skipping_states():
    reg = ManifestRegistry()
    reg.register(manifest(), "user:alice")
    with pytest.raises(IllegalTransitionError):
        reg.activate("demo", "1.0.0", "user:bob")


def test_non_active_agent_refused_by_guard():
    reg = ManifestRegistry()
    reg.register(manifest(), "user:alice")
    sink = ListEventSink()
    result = ExecutionGuard(reg, sink).run(req(), Rt(lambda s: None))
    assert result.status == ResultStatus.REFUSED
    assert sink.events[-1].type == EventType.REFUSED
    with pytest.raises(NotExecutableError):
        reg.get_executable("demo", "1.0.0")


def test_suspended_agent_refused():
    reg = active_registry()
    reg.suspend("demo", "1.0.0", "user:ops")
    assert ExecutionGuard(reg).run(req(), Rt(lambda s: None)).status == ResultStatus.REFUSED


# --- tools / budgets / depth ---
def test_tool_outside_allowlist_refused():
    reg, sink = active_registry(), ListEventSink()
    result = ExecutionGuard(reg, sink).run(req(), Rt(lambda s: s.use_tool("run_tests")))
    assert result.status == ResultStatus.FAILED and result.error.code == "tool_not_allowed"
    assert any(e.type == EventType.TOOL_DENIED for e in sink.events)


def test_context_cannot_grant_tools_beyond_manifest():
    reg = active_registry()
    r = ExecutionGuard(reg).run(req(context=ctx(allowed_tools=["rm_rf"])), Rt(lambda s: None))
    assert r.status == ResultStatus.REFUSED and r.error.code == "context_violation"


def test_allowed_tool_succeeds_with_events():
    sink = ListEventSink()
    r = ExecutionGuard(active_registry(), sink).run(
        req(), Rt(lambda s: s.use_tool("read_file", cost=0.1)))
    assert r.status == ResultStatus.SUCCEEDED and r.usage.steps == 1
    types = [e.type for e in sink.events]
    assert types[0] == EventType.STARTED and types[-1] == EventType.COMPLETED
    assert {e.tenant_id for e in sink.events} == {"t1"}


def test_step_budget_exceeded():
    def work(s):
        for _ in range(4):
            s.use_tool("read_file")
    r = ExecutionGuard(active_registry()).run(req(), Rt(work))
    assert r.status == ResultStatus.FAILED and r.error.code == "budget_exceeded"
    assert r.usage.steps == 3


def test_cost_budget_exceeded():
    r = ExecutionGuard(active_registry()).run(req(), Rt(lambda s: s.use_tool("read_file", 1.5)))
    assert r.error.code == "budget_exceeded"


def test_timeout_budget_exceeded():
    t = iter([0.0, 1000.0, 1000.0, 1000.0, 1000.0])
    reg = active_registry()
    r = ExecutionGuard(reg, clock=lambda: next(t)).run(
        req(context=ctx(limits=ExecutionLimits(timeout_seconds=5, max_steps=3))),
        Rt(lambda s: s.use_tool("read_file")))
    assert r.error.code == "budget_exceeded"


def test_limits_cannot_exceed_manifest():
    reg = active_registry()
    r = ExecutionGuard(reg).run(
        req(context=ctx(limits=ExecutionLimits(max_steps=9999))), Rt(lambda s: None))
    assert r.status == ResultStatus.REFUSED


def test_depth_bounded_and_child_inherits_not_widens():
    reg = active_registry()
    guard = ExecutionGuard(reg)
    session = guard.authorize(req())
    c1 = session.spawn_child("demo", "k2")
    assert c1.context.depth == 1 and c1.context.allowed_tools == ["read_file"]
    assert c1.context.limits.max_steps < 3
    s2 = guard.authorize(c1)
    c2 = s2.spawn_child("demo", "k3")
    s3 = guard.authorize(c2)
    with pytest.raises(DepthExceeded):
        s3.spawn_child("demo", "k4")


# --- escalation / approval ---
def test_agent_cannot_raise_own_autonomy():
    reg = ManifestRegistry()
    reg.register(manifest(), "user:alice")
    for actor in ("demo", "agent:demo"):
        with pytest.raises(AutonomyGrantError):
            reg.request_autonomy_change("demo", "1.0.0", AutonomyLevel.L3, actor)
        with pytest.raises(AutonomyGrantError):
            reg.grant_autonomy("demo", "1.0.0", AutonomyLevel.L3, actor)


def test_autonomy_above_l2_needs_grant_from_other_principal():
    reg = ManifestRegistry()
    reg.register(manifest(autonomy_level="L3", max_autonomy_level="L3"), "user:alice")
    reg.validate("demo", "1.0.0", "user:v")
    with pytest.raises(AutonomyGrantError):
        reg.approve("demo", "1.0.0", "user:bob")
    with pytest.raises(AutonomyGrantError):  # registrant cannot self-grant
        reg.grant_autonomy("demo", "1.0.0", AutonomyLevel.L3, "user:alice")
    reg.grant_autonomy("demo", "1.0.0", AutonomyLevel.L3, "user:carol")
    reg.approve("demo", "1.0.0", "user:bob")
    reg.activate("demo", "1.0.0", "user:bob")
    assert reg.get_executable("demo", "1.0.0").autonomy_level == AutonomyLevel.L3


def test_agent_cannot_drive_lifecycle_or_registrant_approve():
    reg = ManifestRegistry()
    reg.register(manifest(), "user:alice")
    with pytest.raises(SeparationOfDutiesError):
        reg.validate("demo", "1.0.0", "agent:demo")
    reg.validate("demo", "1.0.0", "user:v")
    with pytest.raises(SeparationOfDutiesError):
        reg.approve("demo", "1.0.0", "user:alice")


def test_self_approval_refused():
    r = AgentResult(request_id="r", agent_id="demo", status=ResultStatus.SUCCEEDED)
    for who in ("demo", "agent:demo", "agent:other"):
        with pytest.raises(SelfApprovalError):
            approve_result(r, who)
    assert approve_result(r, "user:bob").approved_by == "user:bob"
    with pytest.raises(ValidationError):
        AgentResult(request_id="r", agent_id="demo", status=ResultStatus.SUCCEEDED,
                    approved_by="demo")


# --- catalog backward compat ---
def test_catalog_loads_and_legacy_shape_still_works(tmp_path):
    ms = load_catalog_manifests(CATALOG)
    assert len(ms) == 17 and all(m.autonomy_level == AutonomyLevel.L0 for m in ms)
    raw = json.loads(CATALOG.read_text(encoding="utf-8"))
    assert raw["catalog_version"] == "1.0.0"
    assert all({"id", "version"} <= set(a) for a in raw["agents"])
    legacy = tmp_path / "c.json"
    legacy.write_text(json.dumps({"catalog_version": "1.0.0",
                                  "agents": [{"id": "requirements", "version": "0.2.0"}]}))
    assert load_catalog_manifests(legacy)[0].id == "requirements"


def test_catalog_ids_match_default_registry():
    from aurora.agent_factory import build_default_registry
    assert {m.id for m in load_catalog_manifests(CATALOG)} == set(
        build_default_registry().list_agents())


def test_exported_schemas_current(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "exp", Path(__file__).resolve().parents[1] / "scripts" / "export_json_schemas.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.main(tmp_path)
    committed = Path(__file__).resolve().parents[1] / "contracts" / "json-schemas"
    for p in tmp_path.glob("*.json"):
        assert (committed / p.name).read_text() == p.read_text(), p.name
