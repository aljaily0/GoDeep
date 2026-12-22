"""Kill switch at run admission: a run is refused BEFORE it starts while the tenant or global switch is on.

The ToolGateway checks the switches only when a tool is called, so a run that calls no tool (echo_agent) used to
complete while the switch was on. `env` runs on SQLite and, with TEST_DATABASE_URL, on real PostgreSQL (see conftest).
"""
import json

from app.agent_kernel import get_agent_kernel
from app.api import app
from app.models import EnterpriseAuditEvent, KernelAgentExecution, Membership, Task
from tests.test_enterprise_core import env  # noqa: F401  (fixture)
from tests.test_increment5_operations import KS, kk  # noqa: F401  (fixture)
from tests.test_kernel_integration import RAN, build_kernel, run


def _tasks(Session, ids):
    db = Session()
    try:
        out = {}
        for name in ("a", "b"):
            org = ids[name]
            uid = db.query(Membership).filter_by(company_id=org, role="owner").first().user_id
            from tests.task_state_helpers import make_task
            t = make_task(db, company_id=org, title=f"task {name}", status="approved", created_by=uid)
            out[name] = t.id
        db.commit()
        return out
    finally:
        db.close()


def _refusals(Session, org):
    db = Session()
    try:
        return [json.loads(r.details) for r in
                db.query(EnterpriseAuditEvent).filter_by(organization_id=org, action="agent.execution.refused")]
    finally:
        db.close()


def _statuses(Session, org):
    db = Session()
    try:
        return [r.status for r in db.query(KernelAgentExecution).filter_by(organization_id=org)
                .order_by(KernelAgentExecution.id)]
    finally:
        db.close()


def test_tenant_kill_switch_refuses_run_without_tool_calls(kk):
    client, ids, h, Session, kernel = kk
    tasks = _tasks(Session, ids)
    RAN.clear()
    on = client.put(KS.format(ids["a"]), json={"active": True, "reason": "incident"}, headers=h["admin_a"])
    assert on.status_code == 200 and on.json()["persistence"] == "database"

    r = run(client, ids["a"], h["admin_a"], tasks["a"], key="ks-admit-0001")
    assert r.status_code == 409 and r.json()["code"] == "kill_switch_active", r.text
    assert "kill switch" in r.json()["detail"] and RAN == []                    # the agent never ran
    assert _statuses(Session, ids["a"]) == ["blocked"]                           # refusal recorded
    ref = _refusals(Session, ids["a"])
    assert len(ref) == 1 and ref[0]["code"] == "kill_switch_active"              # and audited

    ok_b = run(client, ids["b"], h["owner_b"], tasks["b"], key="ks-admit-0002")  # other tenant unaffected
    assert ok_b.status_code == 201 and ok_b.json()["status"] == "succeeded" and RAN == ["echo_agent"]

    client.put(KS.format(ids["a"]), json={"active": False, "reason": "resolved"}, headers=h["admin_a"])
    again = run(client, ids["a"], h["admin_a"], tasks["a"], key="ks-admit-0001")  # refused key was released
    assert again.status_code == 201 and again.json()["status"] == "succeeded"


def test_global_kill_switch_refuses_runs_of_every_tenant(kk):
    client, ids, h, Session, kernel = kk
    tasks = _tasks(Session, ids)
    RAN.clear()
    kernel.stores.kill_switches.set_global(True)                                 # operator break-glass (no HTTP)
    try:
        for name, hdr, key in (("a", "admin_a", "ks-global-001"), ("b", "owner_b", "ks-global-002")):
            r = run(client, ids[name], h[hdr], tasks[name], key=key)
            assert r.status_code == 409 and r.json()["code"] == "kill_switch_active", r.text
            assert [x["code"] for x in _refusals(Session, ids[name])] == ["kill_switch_active"]
        assert RAN == []
    finally:
        kernel.stores.kill_switches.set_global(False)
    r = run(client, ids["a"], h["admin_a"], tasks["a"], key="ks-global-001")
    assert r.status_code == 201 and r.json()["status"] == "succeeded"


def test_kill_switch_admission_in_process_memory_mode(env):
    client, ids, h, Session = env
    kernel = build_kernel()                                                      # stores=None
    app.dependency_overrides[get_agent_kernel] = lambda: kernel
    try:
        tasks = _tasks(Session, ids)
        RAN.clear()
        assert client.put(KS.format(ids["a"]), json={"active": True, "reason": "incident"},
                          headers=h["admin_a"]).json()["persistence"] == "process_memory"
        r = run(client, ids["a"], h["admin_a"], tasks["a"], key="ks-memory-001")
        assert r.status_code == 409 and r.json()["code"] == "kill_switch_active" and RAN == []
        client.put(KS.format(ids["a"]), json={"active": False, "reason": "resolved"}, headers=h["admin_a"])
        r = run(client, ids["a"], h["admin_a"], tasks["a"], key="ks-memory-001")
        assert r.status_code == 201 and RAN == ["echo_agent"]
    finally:
        app.dependency_overrides.pop(get_agent_kernel, None)
