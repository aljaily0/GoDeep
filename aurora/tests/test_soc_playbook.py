"""Phase 6: alert -> incident -> playbook (approval, veto/expiry, verify) on the workflow engine."""
import pytest

from aurora.soc_incident import Alert, IncidentError, IncidentManager, IncidentState, Severity
from aurora.soc_playbook import (
    APPROVAL_SIGNAL, SOC_WORKFLOWS, WORKFLOW_NAME, SocPlaybookDeps, build_soc_activities,
)
from aurora.soc_policy import approval_digest
from aurora.workflow import AdvanceStatus, InMemoryWorkflowHistoryStore, InProcessWorkflowEngine
from tests.soc_rig import Rig


def alert(i="al1", sev=Severity.MEDIUM, **kw):
    return Alert(i, "t1", "edr", "a1", "beacon", sev, **kw)


def test_alert_to_incident_dedup_and_escalation():
    m = IncidentManager()
    inc, created = m.ingest(alert("al1"))
    assert created and inc.state == IncidentState.OPEN
    inc2, created2 = m.ingest(alert("al2", Severity.CRITICAL))
    assert not created2 and inc2 is inc and inc.alert_ids == ["al1", "al2"]
    assert inc.severity == Severity.CRITICAL
    assert [e.kind for e in inc.timeline] == ["alert_received", "alert_deduplicated", "severity_raised"]
    assert m.ingest(alert("al2"))[1] is False and len(inc.alert_ids) == 2   # replay idempotent
    other, c = m.ingest(Alert("x", "t2", "edr", "a1", "beacon", Severity.LOW))   # tenant isolation
    assert c and other is not inc
    _, c = m.ingest(alert("al9", correlation_key="different"))
    assert c


def test_state_machine():
    m = IncidentManager()
    inc, _ = m.ingest(alert())
    with pytest.raises(IncidentError):
        m.transition("t1", inc.incident_id, IncidentState.CONTAINED, "user:a")
    for s in (IncidentState.TRIAGED, IncidentState.CONTAINED, IncidentState.RESOLVED):
        m.transition("t1", inc.incident_id, s, "user:a")
    with pytest.raises(IncidentError):
        m.transition("t1", inc.incident_id, IncidentState.CLOSED, "agent:x")
    m.transition("t1", inc.incident_id, IncidentState.CLOSED, "user:a")
    with pytest.raises(IncidentError):
        m.transition("t2", inc.incident_id, IncidentState.OPEN, "user:a")
    assert m.ingest(alert("new"))[1]       # closed incident no longer absorbs alerts


class Play:
    def __init__(self, level="L2", timeout=600, **rigkw):
        self.r = Rig(**rigkw)
        self.inc_mgr = IncidentManager(self.r.clock)
        self.inc, _ = self.inc_mgr.ingest(alert())
        deps = SocPlaybookDeps(self.r.guard, self.r.gw, self.r.approvals, self.inc_mgr)
        self.store = InMemoryWorkflowHistoryStore()
        self.eng = InProcessWorkflowEngine(self.store, SOC_WORKFLOWS, build_soc_activities(deps),
                                           worker_id="w", clock=self.r.clock)
        self.inp = {"tenant_id": "t1", "project_id": "p", "incident_id": self.inc.incident_id,
                    "asset_id": "a1", "authorization_ref": self.r.auth.authorization_id,
                    "agent_id": f"soc_{level.lower()}", "agent_version": "1.0.0",
                    "requested_by": "user:alice", "observe_tool": "observe_host",
                    "triage_tool": "triage_alert", "contain_tool": "isolate_host",
                    "verify_tool": "check_isolation", "approval_timeout_seconds": timeout,
                    "approval_ttl_seconds": 600, "policy_version": "pv"}
        self.eng.start("wf1", WORKFLOW_NAME, self.inp, "t1")

    def approve(self, who="user:carol", decision="approve", digest=None):
        d = digest or approval_digest("t1", "isolate_host", "a1")
        assert self.eng.signal("wf1", APPROVAL_SIGNAL, {"approver": who, "decision": decision, "subject_digest": d})


def test_playbook_happy_path():
    p = Play()
    assert p.eng.advance("wf1").status == AdvanceStatus.WAITING
    assert p.r.state["isolated"] == set() and p.inc.state == IncidentState.TRIAGED
    p.approve()
    res = p.eng.advance("wf1")
    assert res.status == AdvanceStatus.COMPLETED and res.result["status"] == "contained"
    assert p.r.state["isolated"] == {"a1"} and p.inc.state == IncidentState.CONTAINED
    assert len(p.r.tools["isolate_host"].calls) == 1
    assert p.r.events(__import__("aurora.agent_contract", fromlist=["EventType"]).EventType.TOOL_DENIED) == []


def test_playbook_agent_and_self_approval_ignored_then_veto():
    p = Play()
    p.eng.advance("wf1")
    p.approve("agent:soc_l2")
    p.approve("user:alice")                       # requester cannot approve
    p.approve("user:carol", digest="sha256:bad")  # wrong binding
    assert p.eng.advance("wf1").status == AdvanceStatus.WAITING
    assert p.r.state["isolated"] == set()
    p.approve("user:carol", "reject")
    res = p.eng.advance("wf1")
    assert res.result == {"status": "rejected", "reason": "rejected_by_approver"}
    assert p.r.state["isolated"] == set() and p.r.tools["isolate_host"].calls == []


def test_playbook_approval_expiry():
    p = Play(timeout=300)
    p.eng.advance("wf1")
    p.r.clock.advance(301)
    res = p.eng.advance("wf1")
    assert res.result == {"status": "rejected", "reason": "approval_expired"}
    assert p.r.state["isolated"] == set()


def test_playbook_l1_agent_cannot_contain_even_with_human_approval():
    p = Play(level="L1")
    p.eng.advance("wf1")
    p.approve()
    res = p.eng.advance("wf1")
    assert res.result["status"] == "failed" and res.result["stage"] == "contain"
    assert p.r.state["isolated"] == set() and p.r.tools["isolate_host"].calls == []


def test_playbook_unregistered_asset_or_revoked_authorization_fails_at_observe():
    p = Play()
    p.r.authority.revoke(p.r.auth.authorization_id, "user:ciso", "stop")
    res = p.eng.advance("wf1")
    assert res.result["status"] == "failed" and res.result["stage"] == "observe"


def test_playbook_no_action_when_benign_and_unverified_when_check_fails():
    p = Play(malicious=False)
    assert p.eng.advance("wf1").result == {"status": "no_action"}
    q = Play(verify_ok=False)
    q.eng.advance("wf1")
    q.approve()
    res = q.eng.advance("wf1")
    assert res.result["status"] == "unverified" and q.inc.state == IncidentState.TRIAGED
    assert any(e.detail.get("event") == "containment_unverified" for e in q.inc.timeline)
