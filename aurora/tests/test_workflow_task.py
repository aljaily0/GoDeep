"""First durable workflow: task -> agent run -> verify -> human approval -> complete."""
from datetime import datetime, timedelta, timezone

import pytest

from aurora.agent_contract import AgentManifest, ExecutionLimits
from aurora.execution_guard import ExecutionGuard, ListEventSink
from aurora.platform_registry import ManifestRegistry
from aurora.ports import InMemoryDecisionLedger, InMemoryKillSwitchStore
from aurora.task_workflow import (
    APPROVAL_SIGNAL, TASK_WORKFLOWS, WORKFLOW_NAME, TaskWorkflowDeps, build_task_activities,
)
from aurora.tool_gateway import ToolDefinition, ToolGateway
from aurora.trust import TrustGate, Verdict, VerifierResult
from aurora.workflow import (
    ACT_COMPLETED, AdvanceStatus, InMemoryWorkflowHistoryStore, InProcessWorkflowEngine,
)


class Crash(BaseException):
    pass


class Clock:
    def __init__(self):
        self.now = datetime(2030, 1, 1, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, s):
        self.now += timedelta(seconds=s)


class Report:
    def __init__(self):
        self.calls = 0

    def definition(self):
        return ToolDefinition(name="make_report")

    def call(self, name):
        self.calls += 1
        return f"report:{name}"


class V:
    verifier_id = "tests"

    def __init__(self, verdict=Verdict.ALLOW):
        self.verdict = verdict

    async def verify(self, r):
        return VerifierResult(verifier_id="tests", verdict=self.verdict)


class Rig:
    def __init__(self, verdict=Verdict.ALLOW, timeout=600, store=None):
        self.clock = Clock()
        self.kill = InMemoryKillSwitchStore()
        self.tool, self.sink = Report(), ListEventSink()
        m = AgentManifest(id="demo", name="Demo", version="1.0.0", domain="engineering",
                          tool_permissions=["make_report"],
                          resource_limits=ExecutionLimits(max_steps=20))
        mr = ManifestRegistry()
        mr.register(m, "user:alice")
        mr.validate("demo", "1.0.0", "user:v")
        mr.approve("demo", "1.0.0", "user:bob")
        mr.activate("demo", "1.0.0", "user:bob")
        self.gw = ToolGateway(self.sink, kill_switches=InMemoryKillSwitchStore())  # separate store from the engine's
        self.gw.register_tool(self.tool, "user:ops")
        self.gw.set_tenant_allowlist("t1", {"make_report"}, "user:ops")
        self.gate = TrustGate([V(verdict)], {"tests"}, clock=self.clock)
        self.ledger = InMemoryDecisionLedger(self.clock)
        self.compensated, self.audits = [], []
        deps = TaskWorkflowDeps(
            ExecutionGuard(mr, self.sink), self.gw, self.gate, self.ledger,
            compensator=lambda n, d: self.compensated.append(n),
            audit=self.audits.append, decision_max_age_seconds=3600)
        self.acts = build_task_activities(deps)
        self.store = store or InMemoryWorkflowHistoryStore()
        self.timeout = timeout

    def engine(self, worker="w1"):
        return InProcessWorkflowEngine(self.store, TASK_WORKFLOWS, self.acts, worker_id=worker,
                                       clock=self.clock, kill_switches=self.kill)

    def start(self, iid="wf1"):
        self.engine().start(iid, WORKFLOW_NAME, {
            "tenant_id": "t1", "project_id": "p1", "task_id": "task1", "agent_id": "demo",
            "agent_version": "1.0.0", "requested_by": "user:alice", "tool": "make_report",
            "tool_args": {"name": "q3"}, "approval_timeout_seconds": self.timeout,
            "policy_version": "pv1"}, "t1")

    def digest(self, iid="wf1"):
        ev = [e for e in self.store.read(iid) if e.type == ACT_COMPLETED and "digest" in e.data["result"]]
        return ev[0].data["result"]["digest"]

    def approve(self, who="user:carol", decision="approve", digest=None, iid="wf1"):
        assert self.engine().signal(iid, APPROVAL_SIGNAL, {
            "approver": who, "decision": decision, "subject_digest": digest or self.digest(iid)})


def test_happy_path():
    r = Rig()
    r.start()
    assert r.engine().advance("wf1").status == AdvanceStatus.WAITING     # parked on approval
    assert r.tool.calls == 1 and len(r.ledger) == 0
    r.approve()
    res = r.engine().advance("wf1")
    assert res.status == AdvanceStatus.COMPLETED
    assert res.result["status"] == "completed" and res.result["approved_by"] == "user:carol"
    assert r.compensated == [] and len(r.ledger) == 1 and r.tool.calls == 1


def test_veto_runs_compensation_and_never_completes():
    r = Rig(verdict=Verdict.DENY)
    r.start()
    res = r.engine().advance("wf1")
    assert res.result["status"] == "vetoed" and res.result["reasons"]
    assert r.compensated == ["revert_agent_output"] and len(r.ledger) == 0
    assert not r.engine().signal("wf1", APPROVAL_SIGNAL, {"approver": "user:carol"})


def test_inconclusive_is_also_a_veto():
    r = Rig(verdict=Verdict.INCONCLUSIVE)
    r.start()
    assert r.engine().advance("wf1").result["status"] == "vetoed"


def test_approval_expiry_with_fake_clock_rejects_and_compensates():
    r = Rig(timeout=600)
    r.start()
    assert r.engine().advance("wf1").status == AdvanceStatus.WAITING
    r.clock.advance(599)
    assert r.engine().advance("wf1").status == AdvanceStatus.WAITING
    r.clock.advance(2)
    res = r.engine().advance("wf1")
    assert res.result == {"status": "rejected", "reason": "approval_expired",
                          "compensation_failed": []}
    assert r.compensated == ["revert_agent_output"] and len(r.ledger) == 0


def test_late_approval_after_deadline_is_expired():
    r = Rig(timeout=600)
    r.start()
    r.engine().advance("wf1")
    r.clock.advance(700)
    r.approve()                                   # arrives after the deadline, before the timer is processed
    res = r.engine().advance("wf1")
    assert res.result["reason"] == "approval_expired" and len(r.ledger) == 0


def test_explicit_rejection_compensates():
    r = Rig()
    r.start()
    r.engine().advance("wf1")
    r.approve(decision="reject")
    res = r.engine().advance("wf1")
    assert res.result["status"] == "rejected" and res.result["reason"] == "rejected_by_approver"
    assert r.compensated == ["revert_agent_output"]


@pytest.mark.parametrize("who", ["user:alice", "USER:Alice ", "agent:demo", "agent:other",
                                 "", "agent/demo"])
def test_invalid_approvers_are_refused_but_workflow_keeps_waiting(who):
    r = Rig()
    r.start()
    r.engine().advance("wf1")
    r.approve(who=who)
    res = r.engine().advance("wf1")
    assert res.status == AdvanceStatus.WAITING and len(r.audits) == 1 and len(r.ledger) == 0
    r.approve()                                    # a legitimate approver can still approve
    assert r.engine().advance("wf1").result["status"] == "completed"


def test_approval_bound_to_digest():
    r = Rig()
    r.start()
    r.engine().advance("wf1")
    r.approve(digest="sha256:" + "0" * 64)
    assert r.engine().advance("wf1").status == AdvanceStatus.WAITING and r.audits


def test_replay_determinism_of_whole_workflow():
    r = Rig()
    r.start()
    r.engine().advance("wf1")
    r.approve()
    r.engine().advance("wf1")
    calls = r.tool.calls
    a, b = r.engine("x").state("wf1"), r.engine("y").state("wf1")
    assert a.status == b.status == "completed" and a.result == b.result and a.events == b.events
    assert r.tool.calls == calls and len(r.ledger) == 1


def test_kill_switch_engaged_mid_workflow_halts_at_next_step():
    r = Rig()
    r.start()
    r.engine().advance("wf1")                       # agent ran, verified, waiting
    r.approve()
    r.kill.set_tenant("t1", True)                   # engaged before the "complete" step
    res = r.engine().advance("wf1")
    assert res.status == AdvanceStatus.HALTED
    assert len(r.ledger) == 0 and r.tool.calls == 1


def test_kill_switch_before_start_blocks_agent_run():
    r = Rig()
    r.start()
    r.kill.set_global(True)
    assert r.engine().advance("wf1").status == AdvanceStatus.HALTED
    assert r.tool.calls == 0


def test_kill_switch_inside_gateway_fails_agent_step_without_side_effects():
    r = Rig()
    r.start()
    r.gw.kill_tenant("t1", "user:ops", "test")      # gateway-level switch (engine store is separate)
    res = r.engine().advance("wf1")
    assert res.result["status"] == "failed" and res.result["stage"] == "run_agent"
    assert r.tool.calls == 0


def test_crash_after_agent_ran_does_not_rerun_tool():
    class CrashOnce:
        def __init__(self, inner):
            self.inner, self.armed = inner, True

        def append(self, iid, n, ev):
            if self.armed and ev.type == ACT_COMPLETED and "digest" in ev.data["result"]:
                self.armed = False
                raise Crash()
            self.inner.append(iid, n, ev)

        def __getattr__(self, k):
            return getattr(self.inner, k)
    r = Rig(store=CrashOnce(InMemoryWorkflowHistoryStore()))
    r.start()
    with pytest.raises(Crash):
        r.engine("w1").advance("wf1")
    assert r.tool.calls == 1
    r.clock.advance(61)                             # w1's lease expires
    assert r.engine("w2").advance("wf1").status == AdvanceStatus.WAITING
    assert r.tool.calls == 1                        # memoised by idempotency key
    r.approve()
    assert r.engine("w2").advance("wf1").result["status"] == "completed"
    assert r.tool.calls == 1


def test_crash_during_complete_fails_closed_never_double_consumes():
    r = Rig()
    r.start()
    r.engine().advance("wf1")
    r.approve()
    real = r.acts["complete"]

    def crashing(i, key):
        real(i, key)                                # decision consumed, then the worker dies
        raise Crash()
    r.acts["complete"] = crashing
    with pytest.raises(Crash):
        r.engine("w1").advance("wf1")
    r.acts["complete"] = real
    r.clock.advance(61)
    res = r.engine("w2").advance("wf1")             # single-use decision already spent: fail closed
    assert res.result["status"] == "failed" and res.result["stage"] == "complete"
    assert r.compensated == ["revert_agent_output"] and len(r.ledger) == 1


def test_tampered_task_history_fails_closed():
    import dataclasses
    r = Rig()
    r.start()
    r.engine().advance("wf1")
    log = r.store._logs["wf1"]
    i = next(k for k, e in enumerate(log) if e.type == ACT_COMPLETED)
    log[i] = dataclasses.replace(log[i], data={"seq": 0, "result": {"digest": "sha256:" + "f" * 64}})
    assert r.engine().advance("wf1").status == AdvanceStatus.FAILED_CLOSED


def test_compensation_failure_is_reported_not_hidden():
    r = Rig(verdict=Verdict.DENY)

    def bad(name, data):
        raise RuntimeError("cannot revert")
    r.acts["compensate"] = lambda i, k: bad(i["name"], i)
    r.start()
    eng = r.engine()
    for _ in range(8):
        res = eng.advance("wf1")
        r.clock.advance(100)
        if res.status == AdvanceStatus.COMPLETED:
            break
    assert res.result["status"] == "vetoed" and res.result["compensation_failed"] == ["revert_agent_output"]
