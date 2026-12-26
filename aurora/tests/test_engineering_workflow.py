"""Phase 3: engineering analysis workflow with fake activities (InProcessWorkflowEngine + in-memory history)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from aurora.engineering.workflow import WORKFLOW_NAME, engineering_analysis_workflow
from aurora.ports import InMemoryKillSwitchStore
from aurora.workflow import (AdvanceStatus, InMemoryWorkflowHistoryStore, InProcessWorkflowEngine, NonRetryableError)

INP = {"tenant_id": "t1", "task_id": 7, "execution_id": "ex1", "trace_id": "tr1", "repository_id": 3,
       "request_hash": "h", "revision_attempt": 1, "feedback": []}
ORDER = ["eng.mark_analyzing", "eng.interpret", "eng.collect_context", "eng.plan", "eng.persist_plan",
         "eng.verify_plan", "eng.await_approval"]


class Rig:
    def __init__(self, store=None, kill=None):
        self.store = store or InMemoryWorkflowHistoryStore()
        self.kill = kill or InMemoryKillSwitchStore()
        self.now = datetime(2031, 1, 1, tzinfo=timezone.utc)
        self.log: list[tuple[str, dict]] = []
        self.plan_valid = [True]                 # consumed per eng.plan call
        self.verdict = "pass"
        self.fail_once: dict[str, Exception] = {}
        self.acts = {n: self._mk(n) for n in ORDER + ["eng.fail"]}

    def clock(self):
        return self.now

    def _mk(self, name):
        def act(inp, key):
            self.log.append((name, inp))
            exc = self.fail_once.pop(name, None)
            if exc:
                raise exc
            return getattr(self, "_" + name.split(".")[1])(inp)
        return act

    def _mark_analyzing(self, i): return {}
    def _interpret(self, i): return {"interpretation_ref": "I1"}
    def _collect_context(self, i): return {"context_ref": "C1", "evidence_count": 5}

    def _plan(self, i):
        valid = self.plan_valid.pop(0) if len(self.plan_valid) > 1 else self.plan_valid[0]
        return {"plan_ref": f"P{i['attempt']}", "plan_digest": "d" + str(i["attempt"]), "valid": valid, "attempt": i["attempt"]}

    def _persist_plan(self, i): return {"plan_id": 1, "plan_version": 1, "plan_digest": i["plan_digest"], "valid": i["plan_ref"] and self.plan_valid[0]}
    def _verify_plan(self, i): return {"verdict": self.verdict}
    def _await_approval(self, i): return {}
    def _fail(self, i): return {}

    def engine(self, worker="w1"):
        return InProcessWorkflowEngine(self.store, {WORKFLOW_NAME: engineering_analysis_workflow}, self.acts,
                                       worker_id=worker, clock=self.clock, kill_switches=self.kill)

    def drive(self, eng, iid="eng:7:ex1"):
        for _ in range(50):
            r = eng.advance(iid)
            if r.status == AdvanceStatus.WAITING:
                self.now = r.wake_at + timedelta(seconds=1)
                continue
            return r
        raise AssertionError("did not settle")

    def names(self):
        return [n for n, _ in self.log]


def start(rig, eng=None):
    eng = eng or rig.engine()
    eng.start("eng:7:ex1", WORKFLOW_NAME, INP, "t1")
    return eng


def test_happy_path_activity_order_and_result():
    rig = Rig()
    r = rig.drive(start(rig))
    assert r.status == AdvanceStatus.COMPLETED and rig.names() == ORDER
    assert r.result == {"status": "awaiting_approval", "plan_version": 1, "plan_digest": "d1"}
    plan_in = dict(rig.log)["eng.plan"]
    assert plan_in["interpretation_ref"] == "I1" and plan_in["context_ref"] == "C1" and plan_in["tenant_id"] == "t1"


def test_transient_failure_is_retried():
    rig = Rig()
    rig.fail_once["eng.interpret"] = RuntimeError("provider_error")
    r = rig.drive(start(rig))
    assert r.status == AdvanceStatus.COMPLETED and rig.names().count("eng.interpret") == 2 and "eng.fail" not in rig.names()


def test_non_retryable_goes_to_fail():
    rig = Rig()
    rig.fail_once["eng.interpret"] = NonRetryableError("policy_denied")
    r = rig.drive(start(rig))
    assert rig.names() == ["eng.mark_analyzing", "eng.interpret", "eng.fail"]
    assert r.result == {"status": "failed", "stage": "interpret", "error": "NonRetryableError"}
    assert dict(rig.log)["eng.fail"]["stage"] == "interpret"


def test_exhausted_retries_fail():
    rig = Rig()
    eng = start(rig)
    eng.activities["eng.collect_context"] = lambda i, k: (_ for _ in ()).throw(RuntimeError("x"))
    r = rig.drive(eng)
    assert r.result["status"] == "failed" and r.result["stage"] == "collect_context" and rig.names()[-1] == "eng.fail"


def test_invalid_plan_replans_once_with_feedback_then_succeeds():
    rig = Rig()
    rig.plan_valid = [False, True]
    r = rig.drive(start(rig))
    plans = [i for n, i in rig.log if n == "eng.plan"]
    assert len(plans) == 2 and plans[1]["feedback_from"] == "P1" and plans[1]["attempt"] == 2
    assert r.result["status"] == "awaiting_approval"


def test_invalid_plan_twice_fails_validation_after_persisting():
    rig = Rig()
    rig.plan_valid = [False]
    r = rig.drive(start(rig))
    assert rig.names().count("eng.plan") == 2 and "eng.persist_plan" in rig.names() and "eng.verify_plan" not in rig.names()
    assert r.result["stage"] == "validation" and rig.names()[-1] == "eng.fail"


def test_verifier_fail_goes_to_fail_and_never_awaits_approval():
    rig = Rig()
    rig.verdict = "fail"
    r = rig.drive(start(rig))
    assert r.result["stage"] == "verification" and "eng.await_approval" not in rig.names()


def test_restart_resumes_without_rerunning_completed_activities():
    rig = Rig()
    eng = start(rig)

    class Crash(BaseException):
        pass

    def boom(i, k):
        raise Crash()
    eng.activities["eng.plan"] = boom
    try:
        eng.advance("eng:7:ex1")
    except Crash:
        pass
    done_before = list(rig.names())
    assert done_before == ["eng.mark_analyzing", "eng.interpret", "eng.collect_context"]
    rig.now += timedelta(seconds=120)                                   # lease of the dead worker expires
    eng2 = rig.engine(worker="w2")                                      # "new process", same durable store
    r = rig.drive(eng2)
    assert r.status == AdvanceStatus.COMPLETED
    assert rig.names() == ORDER                                         # completed activities were not re-run


def test_kill_switch_halts_and_runs_nothing_further():
    rig = Rig()
    eng = start(rig)
    rig.kill.set_global(True)
    r = eng.advance("eng:7:ex1")
    assert r.status == AdvanceStatus.HALTED and rig.log == []


def test_kill_switch_mid_run_halts_before_next_activity():
    rig = Rig()
    eng = start(rig)
    orig = eng.activities["eng.interpret"]

    def flip(i, k):
        out = orig(i, k)
        rig.kill.set_global(True)
        return out
    eng.activities["eng.interpret"] = flip
    r = rig.drive(eng)
    assert r.status == AdvanceStatus.HALTED and rig.names() == ["eng.mark_analyzing", "eng.interpret"]
