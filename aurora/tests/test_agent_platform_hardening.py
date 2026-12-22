"""Regression tests for verifier findings A1-A9 (docs/03-validation/increment-reviews/INCREMENT_1_REVIEW.md)."""
import math

import pytest
from pydantic import ValidationError

from aurora.agent_contract import (
    AgentExecutionContext, AgentManifest, AgentRequest, AgentResult, AutonomyLevel, EventType,
    ExecutionLimits, ResultStatus,
)
from aurora.execution_guard import (
    BudgetExceeded, ContextViolation, ExecutionGuard, ListEventSink, SelfApprovalError,
    approve_result,
)
from aurora.platform_registry import (
    AutonomyGrantError, ManifestRegistry, NotExecutableError, SeparationOfDutiesError,
)
from aurora.principals import is_agent_principal


def manifest(**kw):
    base = dict(id="demo", name="Demo", version="1.0.0", domain="engineering",
                tool_permissions=["read_file"])
    base.update(kw)
    return AgentManifest(**base)


def ctx(**kw):
    base = dict(tenant_id="t1", project_id="p1", task_id="k1", trace_id="tr1", sandbox_id="s1",
                policy_version="policy/v1", agent_version="1.0.0", model_version="m1",
                allowed_tools=["read_file"],
                limits=ExecutionLimits(max_steps=50, max_depth=3, cost_budget=1.0))
    base.update(kw)
    return AgentExecutionContext(**base)


def req(**kw):
    return AgentRequest(agent_id="demo", requested_by="user:alice", context=kw.pop("context", ctx()))


def active(m=None):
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


# ---- A1 / A14: non-finite or invalid costs
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0, True, "1"])
def test_a1_invalid_cost_rejected_and_budget_intact(bad):
    s = ExecutionGuard(active()).authorize(req())
    with pytest.raises(ValueError):
        s.step(bad)
    with pytest.raises(ValueError):
        s.use_tool("read_file", bad)
    assert s.cost == 0.0 and s.steps == 0
    with pytest.raises(BudgetExceeded):
        s.step(100.0)


def test_a1_run_with_nan_cost_does_not_succeed():
    r = ExecutionGuard(active()).run(req(), Rt(lambda s: s.step(float("nan"))))
    assert r.status == ResultStatus.FAILED and r.error.code == "runtime_error"


@pytest.mark.parametrize("field", ["cost_budget", "timeout_seconds"])
def test_a14_inf_nan_limits_rejected(field):
    for v in (float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            ExecutionLimits(**{field: v})


# ---- A2: child spend aggregated into parent
def test_a2_children_cannot_multiply_budget():
    guard = ExecutionGuard(active(manifest(resource_limits=ExecutionLimits(
        max_steps=50, cost_budget=1.0, max_depth=3))))
    parent = guard.authorize(req())
    total = 0.0
    with pytest.raises(BudgetExceeded):
        for i in range(10):
            child = guard.authorize(parent.spawn_child("demo", f"c{i}"))
            child.step(0.3)
            total += 0.3
    assert parent.cost <= 1.0 + 1e-9 and total <= 1.0 + 1e-9


def test_a2_grandchild_spend_reaches_root():
    guard = ExecutionGuard(active())
    root = guard.authorize(req())
    c1 = guard.authorize(root.spawn_child("demo", "k2"))
    c2 = guard.authorize(c1.spawn_child("demo", "k3"))
    c2.step(0.4)
    assert root.cost == pytest.approx(0.4) and c1.cost == pytest.approx(0.4)
    assert root.steps == 3  # two spawns + one step


def test_a2_no_step_floor_for_child_when_parent_exhausted():
    guard = ExecutionGuard(active())
    root = guard.authorize(req(context=ctx(limits=ExecutionLimits(max_steps=1, max_depth=3))))
    with pytest.raises(BudgetExceeded):
        root.spawn_child("demo", "k2")   # spawn itself needs a step; the last one is spent


# ---- A3: principal spoofing
@pytest.mark.parametrize("who", ["Agent:x", "AGENT:x", " agent:x", "agent:x ", "agent :x",
                                 "​agent:x", "ａｇｅｎｔ:x", "agent/x", "other_agent", "demo",
                                 "", None])
def test_a3_spoofed_agent_principals_are_agents(who):
    assert is_agent_principal(who, ["other_agent", "demo"])


def test_a3_real_users_not_agents():
    assert not is_agent_principal("user:alice", ["demo"])


def test_a3_registry_refuses_spoofed_agents():
    reg = ManifestRegistry()
    reg.register(manifest(id="other_agent"), "user:alice")
    for who in ("Agent:demo", "AGENT:x", " agent:x", "other_agent"):
        with pytest.raises(SeparationOfDutiesError):
            reg.register(manifest(), who)
        with pytest.raises(SeparationOfDutiesError):
            reg.validate("other_agent", "1.0.0", who)
        with pytest.raises(AutonomyGrantError):
            reg.grant_autonomy("other_agent", "1.0.0", AutonomyLevel.L3, who)


def test_a3_registrant_case_variant_cannot_approve():
    reg = ManifestRegistry()
    reg.register(manifest(), "user:alice")
    reg.validate("demo", "1.0.0", "user:v")
    with pytest.raises(SeparationOfDutiesError):
        reg.approve("demo", "1.0.0", " USER:Alice")


@pytest.mark.parametrize("who", ["Agent:evil", "AGENT:x", " agent:x", "other_agent"])
def test_a3_approve_result_refuses_spoofs(who):
    r = AgentResult(request_id="r", agent_id="demo", status=ResultStatus.SUCCEEDED)
    with pytest.raises(SelfApprovalError):
        approve_result(r, who, ["other_agent"])
    guard = ExecutionGuard(active())
    with pytest.raises(SelfApprovalError):
        guard.approve_result(r, "demo")


def test_a3_result_model_rejects_any_agent_approver():
    for who in ("agent:other", "Agent:x", "demo"):
        with pytest.raises(ValidationError):
            AgentResult(request_id="r", agent_id="demo", status=ResultStatus.SUCCEEDED,
                        approved_by=who)


# ---- A4: immutability / aliasing
def test_a4_models_frozen():
    r = AgentResult(request_id="r", agent_id="demo", status=ResultStatus.SUCCEEDED)
    with pytest.raises(ValidationError):
        r.approved_by = "anyone"
    c = ctx()
    with pytest.raises(ValidationError):
        c.limits.max_steps = 10**6
    with pytest.raises(ValidationError):
        manifest().autonomy_level = AutonomyLevel.L4


def test_a4_registry_returns_copies_and_does_not_alias_input():
    perms = ["read_file"]
    m = manifest(tool_permissions=perms)
    reg = active(m)
    perms.append("shell")
    got = reg.get("demo", "1.0.0")
    got.tool_permissions.append("shell")
    assert reg.get("demo", "1.0.0").tool_permissions == ["read_file"]
    ex = reg.get_executable("demo", "1.0.0")
    ex.tool_permissions.append("shell")
    assert reg.get_executable("demo", "1.0.0").tool_permissions == ["read_file"]


def test_a4_session_limits_snapshot():
    request = req()
    s = ExecutionGuard(active()).authorize(request)
    with pytest.raises(ValidationError):
        request.context.limits.max_steps = 10**6
    assert s.limits.max_steps == 50


# ---- A5: max_autonomy_level is a ceiling even with a grant
def test_a5_grant_cannot_exceed_manifest_ceiling():
    reg = ManifestRegistry()
    reg.register(manifest(autonomy_level="L4", max_autonomy_level="L2"), "user:alice")
    reg.grant_autonomy("demo", "1.0.0", AutonomyLevel.L4, "user:carol")
    with pytest.raises(AutonomyGrantError):
        reg.validate("demo", "1.0.0", "user:v")
    with pytest.raises(AutonomyGrantError):
        reg.approve("demo", "1.0.0", "user:bob")


def test_a5_grant_above_ceiling_rejected_at_activation():
    reg = ManifestRegistry()
    reg.register(manifest(autonomy_level="L3", max_autonomy_level="L3"), "user:alice")
    reg.validate("demo", "1.0.0", "user:v")
    reg.grant_autonomy("demo", "1.0.0", AutonomyLevel.L4, "user:carol")  # grant > ceiling
    with pytest.raises(AutonomyGrantError):
        reg.approve("demo", "1.0.0", "user:bob")


# ---- A6: change after approval needs re-approval; junk levels rejected
def test_a6_autonomy_change_after_approval_resets_state():
    reg = ManifestRegistry()
    reg.register(manifest(), "user:alice")
    reg.validate("demo", "1.0.0", "user:v")
    reg.approve("demo", "1.0.0", "user:bob")
    reg.request_autonomy_change("demo", "1.0.0", AutonomyLevel.L2, "user:alice")
    with pytest.raises(Exception):
        reg.activate("demo", "1.0.0", "user:alice")   # APPROVED lost: illegal transition
    with pytest.raises(NotExecutableError):
        reg.get_executable("demo", "1.0.0")


def test_a6_string_level_validated_not_stored():
    reg = ManifestRegistry()
    reg.register(manifest(), "user:alice")
    with pytest.raises(ValueError):
        reg.request_autonomy_change("demo", "1.0.0", "L9", "user:alice")
    assert reg.get("demo", "1.0.0").autonomy_level == AutonomyLevel.L0
    reg.request_autonomy_change("demo", "1.0.0", "L1", "user:alice")   # valid str coerced
    assert reg.get("demo", "1.0.0").autonomy_level is AutonomyLevel.L1


def test_a6_tampered_content_not_executable():
    reg = active()
    reg._entries[("demo", "1.0.0")].manifest = manifest(tool_permissions=["read_file", "shell"])
    with pytest.raises(NotExecutableError):
        reg.get_executable("demo", "1.0.0")


# ---- A7: depth/limits claims, forged children
def test_a7_forged_child_request_refused():
    guard = ExecutionGuard(active())
    forged = req(context=ctx(depth=1, parent_task_id="k0"))
    with pytest.raises(ContextViolation):
        guard.authorize(forged)


def test_a7_child_request_single_use_and_unmodified():
    guard = ExecutionGuard(active())
    root = guard.authorize(req())
    child = root.spawn_child("demo", "k2")
    widened = child.model_copy(update={"context": child.context.model_copy(
        update={"limits": ExecutionLimits(max_steps=50, cost_budget=1.0)})})
    with pytest.raises(ContextViolation):
        guard.authorize(widened)
    guard2 = ExecutionGuard(active())
    r2 = guard2.authorize(req())
    c = r2.spawn_child("demo", "k2")
    guard2.authorize(c)
    with pytest.raises(ContextViolation):
        guard2.authorize(c)      # replay


def test_a7_depth_reset_attempt_refused():
    guard = ExecutionGuard(active())
    root = guard.authorize(req())
    c1 = guard.authorize(root.spawn_child("demo", "k2"))
    # a runtime fabricates a fresh depth-0 request to escape recursion accounting: it is a
    # new *root* (allowed only if requester_policy permits) ...
    guard.requester_policy = lambda r: r.requested_by.startswith("user:")
    fake = AgentRequest(agent_id="demo", requested_by="agent:demo", context=ctx())
    with pytest.raises(ContextViolation):
        guard.authorize(fake)
    assert c1.depth == 1


# ---- A8: timeouts
def test_a8_manifest_timeout_is_applied():
    m = manifest(timeout_seconds=5, resource_limits=ExecutionLimits(timeout_seconds=60))
    s = ExecutionGuard(active(m)).authorize(
        req(context=ctx(limits=ExecutionLimits(timeout_seconds=60))))
    assert s.limits.timeout_seconds == 5


def test_a8_overrun_without_steps_is_not_success():
    t = {"now": 0.0}

    def clock():
        return t["now"]

    def work(s):
        t["now"] = 100000.0       # long work, no step() calls
    r = ExecutionGuard(active(), clock=clock).run(
        req(context=ctx(limits=ExecutionLimits(timeout_seconds=10))), Rt(work))
    assert r.status == ResultStatus.FAILED and r.error.code == "budget_exceeded"


# ---- A9: run() never raises
def test_a9_run_converts_runtime_exception_to_failed_result():
    sink = ListEventSink()

    def boom(s):
        raise RuntimeError("secret internal detail")
    r = ExecutionGuard(active(), sink).run(req(), Rt(boom))
    assert r.status == ResultStatus.FAILED and r.error.code == "runtime_error"
    assert "secret" not in r.error.message
    assert sink.events[-1].type == EventType.FAILED
