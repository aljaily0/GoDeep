"""Increment 4: regression tests for the Increment 3 verifier findings (aurora side)."""
import dataclasses
import inspect
import os
from collections import deque
from datetime import datetime, timedelta, timezone
from types import MappingProxyType

import pytest

from aurora.agent_contract import (
    AgentExecutionContext, AgentManifest, AgentRequest, EventType, ExecutionLimits,
)
from aurora.execution import HumanApproval, HumanApprovalGate
from aurora.execution_guard import BudgetExceeded, ExecutionGuard, ListEventSink
from aurora.platform_registry import ManifestRegistry
from aurora.ports import DecisionLedger, InMemoryDecisionLedger
from aurora.principals import Principal, is_agent_principal, normalize_principal
from aurora.release import CanaryMetrics, ReleaseController
from aurora.taint import Provenance, Tainted, derive, is_trusted, system, untrusted, user
from aurora.tool_gateway import (
    InjectionBlocked, KillSwitchActive, ToolBlocked, ToolDefinition, ToolGateway,
)
from aurora.trust import GateDecision, TrustGate, Verdict, VerificationRequest, VerifierResult

D = "sha256:" + "a" * 64


def active(tools=("t",)):
    m = AgentManifest(id="demo", name="Demo", version="1.0.0", domain="e",
                      tool_permissions=list(tools))
    mr = ManifestRegistry()
    mr.register(m, "user:alice")
    mr.validate("demo", "1.0.0", "user:v")
    mr.approve("demo", "1.0.0", "user:bob")
    mr.activate("demo", "1.0.0", "user:bob")
    return mr


def session(tools=("t",), sink=None, cost=1.0):
    ctx = AgentExecutionContext(
        tenant_id="t1", project_id="p", task_id="k", trace_id="tr", sandbox_id="s",
        policy_version="p", agent_version="1.0.0", model_version="m", allowed_tools=list(tools),
        limits=ExecutionLimits(cost_budget=cost))
    return ExecutionGuard(active(tools), sink).authorize(
        AgentRequest(agent_id="demo", requested_by="user:alice", context=ctx))


class FileTool:
    def __init__(self, name="t", cost=0.0):
        self.name, self.cost = name, cost
        self.ran = 0

    def definition(self):
        return ToolDefinition(name=self.name, path_args=("path",), cost=self.cost)

    def call(self, path="x", x=None):
        self.ran += 1
        return "read"


def gw_with(tool, sink=None):
    gw = ToolGateway(sink)
    gw.register_tool(tool, "user:ops")
    gw.set_tenant_allowlist("t1", {tool.name}, "user:ops")
    return gw


# ---------------------------------------------------------------- I3A-1
def test_i3a1_facade_cannot_widen_sandbox_or_selection(tmp_path):
    tool, s = FileTool(), session()
    gw = gw_with(tool)
    sandbox = tmp_path / "sb"
    sandbox.mkdir()
    outside = os.path.abspath(os.sep + "Windows")
    caller = gw.caller(selected_by=Provenance.SYSTEM, sandbox_root=str(sandbox))
    # per-call overrides no longer exist
    with pytest.raises(TypeError):
        caller.call(s, "t", {"path": untrusted(outside)}, sandbox_root=os.path.abspath(os.sep))
    with pytest.raises(TypeError):
        caller.call(s, "t", {"path": system("x")}, selected_by=Provenance.USER)
    with pytest.raises(InjectionBlocked):
        caller.call(s, "t", {"path": untrusted(outside)})
    assert tool.ran == 0
    # an unbound (default) facade: tool selection is unlabelled => untrusted => blocked
    with pytest.raises(InjectionBlocked):
        gw.caller().call(s, "t", {"path": system("x")})
    assert caller.call(s, "t", {"path": untrusted("inside.txt")}).value == "read"


def test_i3a1_facade_does_not_expose_gateway():
    caller = ToolGateway().caller()
    assert not hasattr(caller.call, "__self__")
    assert not hasattr(caller, "_call")
    with pytest.raises(AttributeError):
        caller.call = None
    assert "sandbox_root" not in inspect.signature(caller.call).parameters
    assert "selected_by" not in inspect.signature(caller.call).parameters


# ---------------------------------------------------------------- I3A-5 / I2A-11
def test_i3a5_kill_switch_checked_before_args_touched():
    class Evil:
        touched = False

        def __str__(self):
            Evil.touched = True
            return "x"
    sink = ListEventSink()
    tool = FileTool()
    gw = gw_with(tool, sink)
    s = session(sink=sink)
    gw.kill_global("user:ops", "incident")
    for args in ({"x": {("a", 1): 1}}, {"x": Evil()}):
        with pytest.raises(KillSwitchActive):
            gw.call(s, "t", args, selected_by=Provenance.SYSTEM)
    assert not Evil.touched and tool.ran == 0
    kinds = [e.type for e in sink.events]
    assert kinds.count(EventType.TOOL_DENIED) == 2 and kinds.count(EventType.TOOL_CALLED) == 2


def test_i3a5_unserialisable_args_denied_and_audited_without_str():
    class Evil:
        touched = False

        def __str__(self):
            Evil.touched = True
            return "x"
    sink = ListEventSink()
    tool = FileTool()
    gw = gw_with(tool, sink)
    s = session(sink=sink)
    with pytest.raises(ToolBlocked, match="serialisable"):
        gw.call(s, "t", {"x": {("a", 1): 1}}, selected_by=Provenance.SYSTEM)
    # an object with __str__ is rendered by type name only; the call proceeds to policy
    gw.call(s, "t", {"path": system("p"), "x": system(Evil())}, selected_by=Provenance.SYSTEM)
    assert not Evil.touched
    assert any(e.type == EventType.TOOL_DENIED for e in sink.events)


# ---------------------------------------------------------------- I2A-10
def test_i2a10_tool_cost_is_charged_and_bounded():
    tool = FileTool(cost=0.4)
    gw = gw_with(tool)
    s = session(cost=1.0)
    for _ in range(2):
        gw.call(s, "t", {"path": system("p")}, selected_by=Provenance.SYSTEM)
    assert s.cost == pytest.approx(0.8)
    with pytest.raises(BudgetExceeded):
        gw.call(s, "t", {"path": system("p")}, selected_by=Provenance.SYSTEM)
    assert tool.ran == 2


def test_i2a10_cost_validation_and_hash_stability():
    for bad in (-1, float("nan"), float("inf")):
        with pytest.raises(Exception):
            ToolDefinition(name="x", cost=bad)
    assert ToolDefinition(name="x").definition_hash() == ToolDefinition(
        name="x", cost=0.0).definition_hash()
    assert ToolDefinition(name="x", cost=1).definition_hash() != ToolDefinition(
        name="x").definition_hash()


# ---------------------------------------------------------------- I3A-2
@dataclasses.dataclass
class DC:
    x: object


class Box:
    def __init__(self, x):
        self.x = x


def test_i3a2_containers_and_opaque_objects_cannot_launder():
    t = untrusted("evil", Provenance.TOOL_OUTPUT)
    for wrapped in (DC(t), deque([t]), MappingProxyType({"k": t}), {"k": DC([t])}):
        assert not user(wrapped).trusted, wrapped
        assert not is_trusted(wrapped)
    for opaque in (Box(t), lambda: t, object()):
        assert not user(opaque).trusted
        assert not system(opaque).trusted
        assert user(opaque).provenance == Provenance.EXTERNAL
    assert not derive("x", Box(t)).trusted
    # legitimate trusted values still work
    for ok in ("a", 3, None, ["a", {"k": 1.5}], ("a",), {"p": os.sep}, deque(["a"]),
               DC("x"), MappingProxyType({"k": "v"})):
        assert user(ok).trusted, ok
    assert user(DC(user("a"))).trusted and is_trusted(DC(user("a")))


def test_i3a2_known_limitation_unwrap_relabel_is_not_tracked():
    t = untrusted("evil", Provenance.TOOL_OUTPUT)
    # documented limitation: plain strings carry no label
    assert user(t.value).trusted


# ---------------------------------------------------------------- I3A-3
class OkV:
    verifier_id = "tests"

    async def verify(self, r):
        return VerifierResult(verifier_id="tests", verdict=Verdict.ALLOW)


class BadV(OkV):
    async def verify(self, r):
        return VerifierResult(verifier_id="tests", verdict=Verdict.DENY)


def vreq(tenant="t1", approver=None, kind="artifact"):
    return VerificationRequest(subject_digest=D, subject_kind=kind, tenant_id=tenant,
                               policy_version="pv1", producer_principals=("agent:c",),
                               approver=approver)


def _release(c, decision, approval=None, tenant="t1"):
    return c.release(D, None, approval, action="deploy", deploy_canary=lambda *_: None,
                     read_metrics=lambda *_: CanaryMetrics(1000, 0.0, 10.0, 1.0), promote=lambda *_: None,
                     rollback=lambda *_: None, trust_decision=decision, tenant_id=tenant)


def _reasons(res):
    return " | ".join(res.decision.reasons)


def ctl(gate, **kw):
    return ReleaseController(approval_gate=HumanApprovalGate(lambda *_: False),
                             require_trust=True, trust_gate=gate, **kw)


async def test_i3a3_default_never_ignores_explicit_deny():
    denied = await TrustGate([BadV()], {"tests"}).evaluate(vreq())
    c = ReleaseController(approval_gate=HumanApprovalGate(lambda *_: False))   # require_trust False
    assert "trust gate denied" in _reasons(_release(c, denied))
    # no decision at all under the legacy default: unchanged behaviour
    assert "trust gate" not in _reasons(_release(c, None))


async def test_i3a3_decision_is_single_use_with_wired_ledger():
    gate = TrustGate([OkV()], {"tests"})
    d = await gate.evaluate(vreq())
    assert d.decision_id
    ledger = InMemoryDecisionLedger()
    assert isinstance(ledger, DecisionLedger)
    c = ctl(gate, decision_ledger=ledger)
    # blocked for an unrelated reason (no approval): the decision is NOT consumed
    first = _release(c, d)
    assert "already used" not in _reasons(first)
    assert ledger.consume(d.decision_id) is True       # still unused; now consumed here
    # drive consumption through the controller with all other checks passing
    d2 = await gate.evaluate(vreq())
    c2 = ctl(gate)
    c2.approval_gate = type("AG", (), {"evaluate": lambda *a, **k: type(
        "PD", (), {"allowed": True, "reasons": []})()})()
    c2.deployment_gate = type("DG", (), {"evaluate": lambda *a, **k: type(
        "PD", (), {"allowed": True, "reasons": []})()})()
    r1 = _release(c2, d2)
    r2 = _release(c2, d2)
    r3 = _release(c2, d2)
    assert r1.state.value == "promoted"
    assert "already used" in _reasons(r2) and "already used" in _reasons(r3)
    assert r2.state.value == "blocked"


async def test_i3a3_signature_binds_tenant_kind_approver_and_policy():
    gate = TrustGate([OkV()], {"tests"})
    d = await gate.evaluate(vreq(tenant="t1", approver="user:bob"))
    assert d.tenant_id == "t1" and d.subject_kind == "artifact" and d.approver == "user:bob"
    for field, value in (("tenant_id", "t2"), ("subject_kind", "pull_request"),
                         ("approver", "user:eve"), ("producer_principals", ("user:x",)),
                         ("decision_id", "other")):
        assert not gate.verify_decision(d.model_copy(update={field: value})), field
    assert gate.verify_decision(d)
    # wrong release tenant
    assert "tenant does not match" in _reasons(_release(ctl(gate), d, tenant="t2"))
    assert "tenant does not match" in _reasons(_release(ctl(gate), d, tenant=None))
    # policy version expectation
    assert "policy_version mismatch" in _reasons(_release(
        ctl(gate, expected_policy_version="pv2"), d))
    # approver must match the human approval
    appr = HumanApproval(D, "deploy", "user:mallory", datetime.now(timezone.utc),
                         datetime.now(timezone.utc) + timedelta(hours=1), "sig")
    assert "approver does not match" in _reasons(_release(ctl(gate), d, approval=appr))


def test_i3a4_signing_key_minimum_length():
    with pytest.raises(ValueError):
        TrustGate([], set(), signing_key=b"short")
    TrustGate([], set(), signing_key=b"k" * 32)


# ---------------------------------------------------------------- I3A-6 / I3A-7
CONFUSABLE_AGENTS = ["аgent:x", "agеnt:x", "agent∶x", "agent։x",
                     "ᴀgent:x", "aɡent:x", "agent￼:x", "agent|x", "agent x",
                     "AGENT\\x", "agent-x", "аɡеnt:x"]


@pytest.mark.parametrize("who", CONFUSABLE_AGENTS)
def test_i3a6_confusables_classified_as_agents(who):
    assert is_agent_principal(who)
    with pytest.raises(PermissionError):
        ToolGateway().kill_global(who, "r")


def test_i3a6_confusable_of_known_agent_id_and_producer():
    assert is_agent_principal("l3а", ["l3a"])
    assert normalize_principal("dеv") == normalize_principal("dev")
    assert not is_agent_principal("alice") and not is_agent_principal("user:bob")
    assert not is_agent_principal("agentsmith") and not is_agent_principal("service:ops")


async def test_i3a6_cyrillic_producer_spoof_refused_by_trustgate():
    gate = TrustGate([OkV()], {"tests"})
    d = await gate.evaluate(VerificationRequest(
        subject_digest=D, subject_kind="x", tenant_id="t", policy_version="p",
        producer_principals=("dev",), approver="dеv"))
    assert not d.allowed


@pytest.mark.parametrize("bad", ["alice\n", "alice\r\n", "al\nice", " alice", "alice "])
def test_i3a7_principal_id_rejects_newline_and_whitespace(bad):
    with pytest.raises(ValueError):
        Principal("user", bad)


@pytest.mark.parametrize("bad", [" 5 ", "t\n", "", "a\x00b"])
def test_i3a7_tenant_id_must_be_clean(bad):
    with pytest.raises(ValueError):
        Principal("user", "alice", bad)
    assert str(Principal("user", "alice", "tenant-5")) == "user:alice"


# ---------------------------------------------------------------- misc low
def test_i2a13_child_token_map_is_bounded():
    m = AgentManifest(id="demo", name="Demo", version="1.0.0", domain="e",
                      resource_limits=ExecutionLimits(max_steps=10_000))
    mr = ManifestRegistry()
    mr.register(m, "user:alice")
    mr.validate("demo", "1.0.0", "user:v")
    mr.approve("demo", "1.0.0", "user:bob")
    mr.activate("demo", "1.0.0", "user:bob")
    ctx = AgentExecutionContext(
        tenant_id="t1", project_id="p", task_id="k", trace_id="tr", sandbox_id="s",
        policy_version="p", agent_version="1.0.0", model_version="m", allowed_tools=[],
        limits=ExecutionLimits(max_steps=10_000, cost_budget=1.0))
    g = ExecutionGuard(mr)
    s = g.authorize(AgentRequest(agent_id="demo", requested_by="user:alice", context=ctx))
    g._max_child_tokens = 5
    for i in range(20):
        s.spawn_child("demo", f"c{i}")
    assert len(g._children) <= 5
