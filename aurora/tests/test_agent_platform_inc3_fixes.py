"""Regression tests for the Increment 2 verifier findings (I2A-1 .. I2A-8, A7)."""
import asyncio
import math
import time
from datetime import datetime, timedelta, timezone

import pytest

from aurora.agent import Agent
from aurora.agent_contract import (
    AgentExecutionContext, AgentManifest, AgentRequest, ExecutionLimits,
)
from aurora.contracts import AgentResult, TaskSpec, TaskStatus
from aurora.execution import HumanApprovalGate
from aurora.execution_guard import (
    BudgetExceeded, ContextViolation, ExecutionGuard, ListEventSink, ToolNotAllowed,
)
from aurora.orchestrator import GovernanceConfig, Orchestrator
from aurora.platform_registry import ManifestRegistry
from aurora.principals import Principal
from aurora.registry import AgentRegistry
from aurora.release import ReleaseController
from aurora.task_manager import InMemoryTaskManager
from aurora.taint import (
    Allowance, Provenance, TaintPolicy, Tainted, derive, is_trusted, untrusted, user,
)
from aurora.tool_gateway import InjectionBlocked, ToolDefinition, ToolGateway
from aurora.trust import GateDecision, TrustGate, Verdict, VerificationRequest, VerifierResult
from aurora.verification import VerificationEvidence  # noqa: F401  (import check only)

D = "sha256:" + "a" * 64
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731


def active(m=None):
    m = m or AgentManifest(id="demo", name="Demo", version="1.0.0", domain="engineering",
                           tool_permissions=["read_file"])
    mr = ManifestRegistry()
    mr.register(m, "user:alice")
    mr.validate(m.id, m.version, "user:v")
    mr.approve(m.id, m.version, "user:bob")
    mr.activate(m.id, m.version, "user:bob")
    return mr


def req(task="k", limits=None, tenant="t1", tools=("read_file",)):
    ctx = AgentExecutionContext(
        tenant_id=tenant, project_id="p", task_id=task, trace_id="tr", sandbox_id="s",
        policy_version="p", agent_version="1.0.0", model_version="m",
        allowed_tools=list(tools), limits=limits or ExecutionLimits(cost_budget=1.0))
    return AgentRequest(agent_id="demo", requested_by="user:alice", context=ctx)


SPOOFS = ["agent:x", "Agent:x", " agent:x", "AGENT:x", "agent​:x", "ａgent:x", "",
          None, 42, Principal("agent", "x")]


# ------------------------------------------------------------------ I2A-1
class T:
    def __init__(self, name="read_file"):
        self.name = name

    def definition(self):
        return ToolDefinition(name=self.name)

    def call(self, **kw):
        return "ok"


@pytest.mark.parametrize("who", SPOOFS)
def test_i2a1_gateway_admin_refuses_every_agent_spelling(who):
    gw = ToolGateway()
    for fn in (lambda: gw.register_tool(T(), who),
               lambda: gw.set_tenant_allowlist("t1", {"x"}, who),
               lambda: gw.kill_global(who, "r"), lambda: gw.resume_global(who, "r"),
               lambda: gw.kill_tenant("t1", who, "r"), lambda: gw.resume_tenant("t1", who, "r")):
        with pytest.raises(PermissionError):
            fn()


def test_i2a1_typed_user_principal_and_known_agent_ids():
    gw = ToolGateway(known_agent_ids={"planner"})
    gw.kill_global(Principal("user", "ops"), "typed ok")
    with pytest.raises(PermissionError):
        gw.resume_global("planner", "r")           # a registered agent id is not an operator


@pytest.mark.parametrize("who", SPOOFS)
def test_i2a1_allowance_refuses_agent_spellings(who):
    with pytest.raises(ValueError):
        Allowance("t", None, who, "reason")
    Allowance("t", None, "user:ops", "reason")


async def test_i2a1_trustgate_refuses_agent_spellings_as_approver():
    class V:
        verifier_id = "a"

        async def verify(self, r):
            return VerifierResult(verifier_id="a", verdict=Verdict.ALLOW)
    for who in ("Agent:x", " agent:x", "AGENT:x"):
        d = await TrustGate([V()], {"a"}).evaluate(VerificationRequest(
            subject_digest=D, subject_kind="x", tenant_id="t", policy_version="p",
            producer_principals=("dev",), approver=who))
        assert not d.allowed, who


def test_i2a1_caller_facade_has_no_admin_surface():
    gw = ToolGateway()
    c = gw.caller()
    assert hasattr(c, "call")
    for name in ("kill_global", "resume_global", "register_tool", "set_tenant_allowlist",
                 "policy", "kill_tenant", "sink"):
        assert not hasattr(c, name), name
    with pytest.raises(AttributeError):
        c.call = None


def test_i2a1_facade_call_works():
    mr = active()
    s = ExecutionGuard(mr).authorize(req())
    gw = ToolGateway()
    gw.register_tool(T(), "user:ops")
    gw.set_tenant_allowlist("t1", {"read_file"}, "user:ops")
    assert gw.caller(selected_by=Provenance.USER).call(s, "read_file", {}).value == "ok"


# ------------------------------------------------------------------ I2A-2
@pytest.mark.parametrize("approver", ["Dev", " dev", "DEV​", "ｄev"])
async def test_i2a2_approver_spelling_of_producer_refused(approver):
    class V:
        verifier_id = "a"

        async def verify(self, r):
            return VerifierResult(verifier_id="a", verdict=Verdict.ALLOW)
    d = await TrustGate([V()], {"a"}).evaluate(VerificationRequest(
        subject_digest=D, subject_kind="x", tenant_id="t", policy_version="p",
        producer_principals=("dev",), approver=approver))
    assert not d.allowed and any("producer cannot approve" in r for r in d.reasons)


async def test_i2a2_verifier_id_spelling_of_producer_refused():
    class V:
        verifier_id = "Dev"

        async def verify(self, r):
            return VerifierResult(verifier_id="Dev", verdict=Verdict.ALLOW)
    d = await TrustGate([V()], {"Dev"}).evaluate(VerificationRequest(
        subject_digest=D, subject_kind="x", tenant_id="t", policy_version="p",
        producer_principals=("dev",)))
    assert not d.allowed and any("independent" in r for r in d.reasons)


# ------------------------------------------------------------------ I2A-3
def test_i2a3_session_state_is_read_only():
    s = ExecutionGuard(active()).authorize(req())
    s.step(0.5)
    for name, val in (("cost", 0.0), ("steps", 0), ("allowed", frozenset({"shell"})),
                      ("parent", None), ("limits", ExecutionLimits()), ("depth", 0),
                      ("manifest", None), ("request", None)):
        with pytest.raises(AttributeError):
            setattr(s, name, val)
    assert s.cost == 0.5 and s.steps == 1
    with pytest.raises(ToolNotAllowed):
        s.use_tool("shell")
    with pytest.raises(BudgetExceeded):
        s.step(0.6)


# ------------------------------------------------------------------ I2A-4
def test_i2a4_nan_limits_refused_by_authorize():
    g = ExecutionGuard(active())
    base = req()
    bad_limits = [ExecutionLimits.model_construct(
        max_depth=3, max_steps=50, timeout_seconds=300.0, cost_budget=math.nan),
        ExecutionLimits.model_construct(
            max_depth=3, max_steps=50, timeout_seconds=math.nan, cost_budget=1.0),
        ExecutionLimits.model_construct(
            max_depth=3, max_steps=50, timeout_seconds=300.0, cost_budget=-1.0)]
    for lim in bad_limits:
        ctx = base.context.model_copy(update={"limits": lim})
        with pytest.raises(ContextViolation):
            g.authorize(base.model_copy(update={"context": ctx}))
    ctx2 = base.context.model_copy(update={"limits": base.context.limits.model_copy(
        update={"cost_budget": math.nan})})
    with pytest.raises(ContextViolation):
        g.authorize(base.model_copy(update={"context": ctx2}))


# ------------------------------------------------------------------ I2A-5
class A(Agent):
    agent_id = "demo"
    ran = 0
    version = "1.0.0"

    async def execute(self, task, context):
        A.ran += 1
        return AgentResult()


async def test_i2a5_ungoverned_orchestrator_refuses_when_manifests_attached():
    mr = active()
    mr.suspend("demo", "1.0.0", "user:ops")
    reg = AgentRegistry(manifests=mr)
    reg.register(A())
    A.ran = 0
    rec = await Orchestrator(reg, InMemoryTaskManager()).execute(
        TaskSpec(name="t", assigned_agent="demo"))
    assert rec.status == TaskStatus.BLOCKED and A.ran == 0
    # no manifests attached: legacy ungoverned behaviour unchanged
    reg2 = AgentRegistry()
    reg2.register(A())
    rec = await Orchestrator(reg2, InMemoryTaskManager()).execute(
        TaskSpec(name="t", assigned_agent="demo"))
    assert rec.status == TaskStatus.SUCCEEDED and A.ran == 1


# ------------------------------------------------------------------ I2A-6
def test_i2a6_labels_cannot_launder_untrusted_content():
    out = untrusted("evil@x.com", Provenance.TOOL_OUTPUT, "web")
    assert not user(out).trusted and user(out).provenance == Provenance.TOOL_OUTPUT
    assert not Tainted(out, Provenance.USER).trusted
    assert not Tainted([out], Provenance.SYSTEM).trusted
    assert not Tainted({"k": out}, Provenance.USER).trusted
    assert not Tainted({out: "v"}, Provenance.USER).trusted
    assert user("plain").trusted


def test_i2a6_vacuous_trust_and_dict_keys():
    for empty in ([], {}, (), set()):
        assert not derive("evil", empty).trusted
        assert not is_trusted(empty)
    assert not derive("evil").trusted
    assert not is_trusted({"evil@x.com": user("a")})          # unlabelled key
    assert not is_trusted({untrusted("k"): user("a")})
    assert is_trusted({user("k"): user("a")})
    assert derive("x", user("a"), user("b")).trusted


def test_i2a6_gateway_blocks_laundered_args():
    mr = active(AgentManifest(id="demo", name="D", version="1.0.0", domain="e",
                              tool_permissions=["send"]))
    s = ExecutionGuard(mr).authorize(req(tools=("send",)))

    class Send:
        def definition(self):
            return ToolDefinition(name="send", security_relevant_args=("recipient",))

        def call(self, recipient):
            return "sent"
    gw = ToolGateway(policy=TaintPolicy())
    gw.register_tool(Send(), "user:ops")
    gw.set_tenant_allowlist("t1", {"send"}, "user:ops")
    out = untrusted("evil@x.com", Provenance.TOOL_OUTPUT)
    for recipient in (user(out), Tainted(out, Provenance.USER), derive("evil@x.com", []),
                      {"evil@x.com": user("a")}):
        with pytest.raises(InjectionBlocked):
            gw.call(s, "send", {"recipient": recipient}, selected_by=Provenance.USER)
    assert gw.call(s, "send", {"recipient": user("ok@corp.com")},
                   selected_by=Provenance.USER).value == "sent"


# ------------------------------------------------------------------ I2A-7
class OkV:
    verifier_id = "tests"

    async def verify(self, r):
        return VerifierResult(verifier_id="tests", verdict=Verdict.ALLOW)


def vreq():
    return VerificationRequest(subject_digest=D, subject_kind="x", tenant_id="t",
                               policy_version="p", producer_principals=("agent:c",))


def test_i2a7_incoherent_decision_cannot_be_constructed():
    from aurora.trust import Verdict as Vd
    with pytest.raises(Exception):
        GateDecision(allowed=True, verdict=Vd.DENY, reasons=("vetoed",), subject_digest=D,
                     policy_version="x")
    with pytest.raises(Exception):
        GateDecision(allowed=True, verdict=Vd.ALLOW, subject_digest=D, policy_version="x",
                     results=(VerifierResult(verifier_id="a", verdict=Vd.DENY),))


def _release(controller, decision):
    return controller.release(
        D, None, None, action="deploy",
        deploy_canary=lambda *_: None, read_metrics=lambda *_: None,
        promote=lambda *_: None, rollback=lambda *_: None, trust_decision=decision)


def _unverified(res):
    return any("could not be verified" in r for r in res.decision.reasons)


async def test_i2a7_release_binds_decision_to_issuing_gate():
    gate = TrustGate([OkV()], {"tests"})
    good = await gate.evaluate(vreq())
    assert good.allowed and good.signature and good.decided_at

    def ctl(g=gate, **kw):
        return ReleaseController(approval_gate=HumanApprovalGate(lambda *_: False),
                                 require_trust=True, trust_gate=g, **kw)
    assert not _unverified(_release(ctl(), good))
    # hand-built but coherent decision: no signature
    forged = GateDecision(allowed=True, verdict=Verdict.ALLOW, subject_digest=D, policy_version="p")
    assert _unverified(_release(ctl(), forged))
    # signature copied onto edited content
    edited = good.model_copy(update={"policy_version": "other"})
    assert _unverified(_release(ctl(), edited))
    # decision from a different gate
    other = await TrustGate([OkV()], {"tests"}).evaluate(vreq())
    assert _unverified(_release(ctl(), other))
    # no gate configured: cannot verify -> refuse
    assert _unverified(_release(ReleaseController(
        approval_gate=HumanApprovalGate(lambda *_: False), require_trust=True), good))
    # shared signing key across gates is accepted
    k = b"k" * 32
    g1, g2 = TrustGate([OkV()], {"tests"}, signing_key=k), TrustGate([OkV()], {"tests"},
                                                                       signing_key=k)
    assert not _unverified(_release(ctl(g2), await g1.evaluate(vreq())))


async def test_i2a7_stale_and_future_decisions_rejected():
    now = [datetime(2030, 1, 1, tzinfo=timezone.utc)]
    gate = TrustGate([OkV()], {"tests"}, clock=lambda: now[0])
    d = await gate.evaluate(vreq())
    assert gate.verify_decision(d, 300)
    now[0] += timedelta(seconds=301)
    assert not gate.verify_decision(d, 300)
    assert gate.verify_decision(d, None)
    now[0] -= timedelta(seconds=3600)               # decision dated in the future
    assert not gate.verify_decision(d, None)
    assert not gate.verify_decision("nope") and not gate.verify_decision(None)


# ------------------------------------------------------------------ TrustGate timeout (I2A-8)
class Blocking:
    verifier_id = "blk"

    async def verify(self, r):
        time.sleep(0.3)           # blocks the loop; cannot be pre-empted
        return VerifierResult(verifier_id="blk", verdict=Verdict.ALLOW)


class Raiser:
    def __init__(self, exc):
        self.verifier_id, self.exc = "rz", exc

    async def verify(self, r):
        raise self.exc


async def test_trustgate_blocking_verifier_late_allow_is_denied():
    d = await TrustGate([Blocking()], {"blk"}, timeout_seconds=0.1).evaluate(vreq())
    assert not d.allowed and any("timeout" in r for r in d.reasons)


@pytest.mark.parametrize("exc", [SystemExit(1), asyncio.CancelledError(), GeneratorExit(),
                                 RuntimeError("x")])
async def test_trustgate_base_exceptions_become_deny(exc):
    d = await TrustGate([Raiser(exc)], {"rz"}).evaluate(vreq())
    assert not d.allowed and d.verdict == Verdict.DENY


async def test_trustgate_own_cancellation_still_propagates():
    class Hang:
        verifier_id = "h"

        async def verify(self, r):
            await asyncio.sleep(10)
    t = asyncio.create_task(TrustGate([Hang()], {"h"}, timeout_seconds=30).evaluate(vreq()))
    await asyncio.sleep(0.05)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t


@pytest.mark.parametrize("bad", [math.nan, math.inf, 0, -1, True])
def test_trustgate_rejects_non_finite_timeout(bad):
    with pytest.raises(ValueError):
        TrustGate([], set(), timeout_seconds=bad)


# ------------------------------------------------------------------ A7 ledger
def test_a7_fresh_roots_share_a_task_ledger():
    g = ExecutionGuard(active())
    total = 0.0
    with pytest.raises(BudgetExceeded):
        for _ in range(10):
            g.authorize(req()).step(0.9)           # runtime mints its own roots
            total += 0.9
    assert total <= 1.0                            # previously 9.0 spent
    # different task id is a separate per-task ledger (documented: needs tenant_budgets)
    g.authorize(req(task="other")).step(0.9)


def test_a7_tenant_budget_bounds_varied_task_ids_and_unknown_tenants_refused():
    g = ExecutionGuard(active(), tenant_budgets={"t1": ExecutionLimits(
        max_steps=1000, cost_budget=2.0)})
    spent = 0.0
    with pytest.raises(BudgetExceeded):
        for i in range(10):
            g.authorize(req(task=f"k{i}")).step(0.9)
            spent += 0.9
    assert spent <= 2.0
    with pytest.raises(ContextViolation, match="no configured budget"):
        g.authorize(req(tenant="stranger"))


def test_a7_children_still_debit_and_ledger_can_be_disabled():
    g = ExecutionGuard(active())
    root = g.authorize(req())
    child = g.authorize(root.spawn_child("demo", "c1"))
    child.step(0.5)
    assert root.cost == pytest.approx(0.5)
    free = ExecutionGuard(active(), per_task_ledger=False)
    for _ in range(3):
        free.authorize(req()).step(0.9)            # legacy behaviour when explicitly disabled
