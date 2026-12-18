"""The legacy (non-kernel) agent routes honour the agent kill switch, like the governed route.

POST /api/companies/{id}/agents/{id}/run and POST /api/companies/{id}/ai-ceo/agents/{id}/execute-assigned-tasks
used to run while the tenant or global kill switch was on (they never call the kernel). They now refuse with 409
`kill_switch_active` before anything runs, and audit the refusal. Runs on SQLite and (TEST_DATABASE_URL) PostgreSQL.
"""
import json

import pytest

from app.agent_kernel import get_agent_kernel
from app.api import app
from app.config import settings
from app.kernel_stores import KernelStores, metadata
from app.models import Agent, AgentExecution, AuditLog, Task
from tests.test_enterprise_core import env  # noqa: F401  (fixture used by sw)
from tests.test_kernel_integration import build_kernel
from tests.test_legacy_software_rls_increment7 import sw  # noqa: F401  (fixture)

RUN = "/api/companies/{org}/agents/{aid}/run"
EXEC = "/api/companies/{org}/ai-ceo/agents/{aid}/execute-assigned-tasks"


@pytest.fixture(autouse=True)
def _legacy_on(monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", None)
    monkeypatch.setattr(settings, "openai_model", None)
    monkeypatch.setattr(settings, "allow_legacy_agent_run", True)


@pytest.fixture(params=["memory", "database"])
def kernel(request, sw):
    _, _, _, Session = sw
    k = build_kernel()
    if request.param == "database":
        engine = Session.kw["bind"]
        if engine.dialect.name != "postgresql":
            metadata.create_all(engine)
        k.stores = KernelStores(Session)
    app.dependency_overrides[get_agent_kernel] = lambda: k
    yield k
    app.dependency_overrides.pop(get_agent_kernel, None)


def _agent(Session, org, tools):
    db = Session()
    a = Agent(company_id=org, name="legacy-ks", purpose="ops", allowed_tools_json=json.dumps(tools), is_enabled=True)
    db.add(a); db.commit()
    aid = a.id
    db.close()
    return aid


def _set(kernel, client, h, org, on):
    if kernel.stores is None:
        kernel.memory_set_tenant_kill(org, on, "user:test", "test")
    else:
        r = client.put(f"/api/v1/organizations/{org}/agent-kill-switch",
                       json={"active": on, "reason": "test switch"}, headers=h["owner_a"])
        assert r.status_code == 200, r.text


def _counts(Session, org):
    db = Session()
    try:
        return (db.query(AgentExecution).filter_by(company_id=org).count(),
                db.query(Task).filter_by(company_id=org).count(),
                [json.loads(a.details or "{}") for a in
                 db.query(AuditLog).filter_by(company_id=org, action="agent.legacy_run_refused")])
    finally:
        db.close()


def test_legacy_run_refused_while_tenant_switch_on(sw, kernel):
    client, ids, h, Session = sw
    org = ids["a"]
    aid = _agent(Session, org, ["plan.generate", "task.create"])
    _set(kernel, client, h, org, True)
    runs0, tasks0, _ = _counts(Session, org)
    r = client.post(RUN.format(org=org, aid=aid), json={"goal": "make a plan please"}, headers=h["operator_a"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "kill_switch_active"
    assert r.headers["Deprecation"]                                   # still signalled as deprecated
    runs1, tasks1, refused = _counts(Session, org)
    assert (runs1, tasks1) == (runs0, tasks0)                         # nothing ran, nothing created
    assert len(refused) == 1 and refused[0]["route"] == "agents/run" and refused[0]["scope"] == "tenant"

    _set(kernel, client, h, org, False)
    ok = client.post(RUN.format(org=org, aid=aid), json={"goal": "make a plan please"}, headers=h["operator_a"])
    assert ok.status_code == 200, ok.text


def test_execute_assigned_tasks_refused_while_tenant_switch_on(sw, kernel):
    client, ids, h, Session = sw
    org = ids["a"]
    aid = _agent(Session, org, ["task.execute_internal"])
    _set(kernel, client, h, org, True)
    runs0, tasks0, _ = _counts(Session, org)
    r = client.post(EXEC.format(org=org, aid=aid), json={"request_id": "req-kill-switch-01", "task_ids": [1]},
                    headers=h["operator_a"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "kill_switch_active"
    runs1, tasks1, refused = _counts(Session, org)
    assert (runs1, tasks1) == (runs0, tasks0)
    assert [x["route"] for x in refused] == ["ai-ceo/execute-assigned-tasks"]
    _set(kernel, client, h, org, False)


def test_switch_of_other_tenant_does_not_block(sw, kernel):
    client, ids, h, Session = sw
    org = ids["a"]
    aid = _agent(Session, org, ["plan.generate", "task.create"])
    if kernel.stores is None:
        kernel.memory_set_tenant_kill(ids["b"], True, "user:test", "test")
    else:
        assert client.put(f"/api/v1/organizations/{ids['b']}/agent-kill-switch",
                          json={"active": True, "reason": "test switch"}, headers=h["owner_b"]).status_code == 200
    r = client.post(RUN.format(org=org, aid=aid), json={"goal": "make a plan please"}, headers=h["operator_a"])
    assert r.status_code == 200, r.text


def test_global_switch_refuses_legacy_run(sw, kernel):
    client, ids, h, Session = sw
    org = ids["a"]
    aid = _agent(Session, org, ["plan.generate", "task.create"])
    store = kernel.stores.kill_switches if kernel.stores is not None else kernel.tool_gateway(org)._kill
    store.set_global(True)
    try:
        r = client.post(RUN.format(org=org, aid=aid), json={"goal": "make a plan please"}, headers=h["operator_a"])
        assert r.status_code == 409 and r.json()["detail"]["code"] == "kill_switch_active", r.text
        assert _counts(Session, org)[2][-1]["scope"] == "global"
    finally:
        store.set_global(False)
