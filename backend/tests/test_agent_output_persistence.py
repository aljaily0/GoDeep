"""Phase 1: agent reports are durably persisted as ExecutionArtifacts (same transaction as the execution row),
referenced from output_refs, retrievable through the v1 API, redacted for secrets and tenant/classification gated.

Runs on SQLite and, with TEST_DATABASE_URL, on PostgreSQL (the `env` fixture)."""
import json

import pytest
from sqlalchemy import select

from aurora.agent import Agent
from aurora.agent_contract import AgentManifest, SecurityPolicy
from aurora.contracts import AgentResult
from aurora.platform_registry import ManifestRegistry

import app.agent_kernel as ak
from app.agent_kernel import AgentKernel, get_agent_kernel
from app.api import app
from app.models import (
    ExecutionArtifact, KernelAgentExecution, Membership, OutboxEvent, Task, VerificationRecord,
)
from app.task_lifecycle import transition
from tests.test_enterprise_core import env  # noqa: F401  (fixture)
from tests.test_kernel_integration import ORG, _grant, run

AWS = "AKIA" + "Z3X7Q9PLM2NB5VCD"   # synthetic, split so repository secret scanners do not flag the fixture
GHP = "ghp_" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bD1fG3hJ5"


class ReportAgent(Agent):
    agent_id, version = "report_agent", "0.1.0"

    async def execute(self, task, context):
        return AgentResult(summary="analysed", metadata={"report": {"finding": "ok", "n": 3,
                                                                      "payload": task.constraints["payload"]}})


class LeakyAgent(ReportAgent):
    agent_id = "leaky_agent"

    async def execute(self, task, context):
        return AgentResult(metadata={"report": {"note": f"key {AWS} found", "github": GHP, "safe": "text",
                                                "multi": f"line one\nsecret {AWS}\nline three"}})


class BadReportAgent(ReportAgent):
    agent_id = "bad_agent"

    async def execute(self, task, context):
        return AgentResult(output_refs=["ref:own"], metadata={"report": ["not", "an", "object"]})


class RestrictedAgent(ReportAgent):
    agent_id = "restricted_agent"


def kernel_with_agents():
    m = ManifestRegistry()
    for cls, klass in ((ReportAgent, "internal"), (LeakyAgent, "internal"), (BadReportAgent, "internal"),
                       (RestrictedAgent, "restricted")):
        man = AgentManifest(id=cls.agent_id, name=cls.agent_id, version="0.1.0", domain="engineering",
                            security_policy=SecurityPolicy(data_classification=klass))
        m.register(man, "service:registrar")
        m.validate(man.id, man.version, "service:approver")
        m.approve(man.id, man.version, "service:approver")
        m.activate(man.id, man.version, "service:approver")
    return AgentKernel(m, [ReportAgent(), LeakyAgent(), BadReportAgent(), RestrictedAgent()])


@pytest.fixture
def kenv(env):
    client, ids, h, Session = env
    kernel = kernel_with_agents()
    app.dependency_overrides[get_agent_kernel] = lambda: kernel
    db = Session()
    tasks = {}
    for name, org in (("a", ids["a"]), ("b", ids["b"])):
        uid = db.query(Membership).filter_by(company_id=org, role="owner").first().user_id
        t = Task(company_id=org, title=f"task {name}", created_by=uid)
        db.add(t)
        db.flush()
        transition(db, t, "APPROVED", actor_user_id=uid, operation="approved")
        tasks[name] = t.id
    db.commit()
    db.close()
    yield client, ids, h, Session, kernel, tasks
    app.dependency_overrides.pop(get_agent_kernel, None)


def artifacts(Session, **flt):
    db = Session()
    try:
        return list(db.execute(select(ExecutionArtifact).filter_by(**flt)).scalars())
    finally:
        db.close()


def test_report_is_persisted_referenced_and_retrievable(kenv):
    client, ids, h, Session, _, tasks = kenv
    r = run(client, ids["a"], h["admin_a"], tasks["a"], agent="report_agent", key="key-art-00001",
            payload={"q": 1})
    assert r.status_code == 201, r.text
    ex = r.json()
    assert ex["status"] == "succeeded"
    (art,) = artifacts(Session, execution_id=ex["id"])
    assert ex["output_refs"] == [f"artifact:{art.id}"]
    assert (art.organization_id, art.task_id, art.kind, art.media_type) == (ids["a"], tasks["a"], "agent_report",
                                                                           "application/json")
    assert art.producer == "agent:report_agent@0.1.0" and art.classification == "internal"
    assert art.size_bytes == len(art.content.encode()) and len(art.sha256) == 64
    content = json.loads(art.content)
    assert content["summary"] == "analysed" and content["report"]["payload"] == {"q": 1}
    prov = json.loads(art.provenance)
    assert prov["agent_id"] == "report_agent" and prov["version"] == "0.1.0" and prov["execution_id"] == ex["id"]
    assert prov["task_id"] == tasks["a"] and prov["trace_id"] == ex["trace_id"] and prov["correlation_id"] is not None
    # retrieval: execution route, task routes
    got = client.get(ORG.format(ids["a"]) + f"/agent-executions/{ex['id']}/artifacts", headers=h["viewer_a"])
    assert got.status_code == 200 and got.json()["items"][0]["json"]["report"]["finding"] == "ok"
    lst = client.get(ORG.format(ids["a"]) + f"/tasks/{tasks['a']}/artifacts", headers=h["viewer_a"]).json()["items"]
    assert [i["id"] for i in lst] == [art.id] and "content" not in lst[0]
    one = client.get(ORG.format(ids["a"]) + f"/tasks/{tasks['a']}/artifacts/{art.id}", headers=h["viewer_a"])
    assert one.status_code == 200 and one.json()["sha256"] == art.sha256 and one.json()["json"] == content
    # the digest of the execution covers the artifact ref
    assert ex["result_digest"].startswith("sha256:")


def test_restart_persistence_new_session_and_new_kernel(kenv):
    client, ids, h, Session, _, tasks = kenv
    ex = run(client, ids["a"], h["admin_a"], tasks["a"], agent="report_agent", key="key-art-00002").json()
    app.dependency_overrides[get_agent_kernel] = lambda: kernel_with_agents()   # "restarted" process: fresh kernel
    again = client.get(ORG.format(ids["a"]) + f"/agent-executions/{ex['id']}/artifacts", headers=h["owner_a"])
    assert again.status_code == 200 and again.json()["items"][0]["ref"] == ex["output_refs"][0]
    db = Session()   # brand-new session
    assert db.get(KernelAgentExecution, ex["id"]).output_refs == json.dumps(ex["output_refs"])
    db.close()


def test_idempotent_replay_creates_no_second_artifact(kenv):
    client, ids, h, Session, _, tasks = kenv
    first = run(client, ids["a"], h["admin_a"], tasks["a"], agent="report_agent", key="key-art-00003")
    replay = run(client, ids["a"], h["admin_a"], tasks["a"], agent="report_agent", key="key-art-00003")
    assert replay.headers["idempotent-replay"] == "true" and replay.json() == first.json()
    assert len(artifacts(Session, organization_id=ids["a"])) == 1


def test_unique_execution_kind_is_a_backstop(kenv):
    client, ids, h, Session, _, tasks = kenv
    ex = run(client, ids["a"], h["admin_a"], tasks["a"], agent="report_agent", key="key-art-00004").json()
    from sqlalchemy.exc import IntegrityError
    db = Session()
    db.add(ExecutionArtifact(id="dup-" + "0" * 32, organization_id=ids["a"], task_id=tasks["a"], execution_id=ex["id"],
                             kind="agent_report", content="{}", sha256="0" * 64))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.close()


def test_secrets_are_redacted_before_storage(kenv):
    client, ids, h, Session, _, tasks = kenv
    ex = run(client, ids["a"], h["admin_a"], tasks["a"], agent="leaky_agent", key="key-art-00005").json()
    (art,) = artifacts(Session, execution_id=ex["id"])
    assert AWS not in art.content and GHP not in art.content and AWS not in art.provenance
    body = json.loads(art.content)["report"]
    assert body["safe"] == "text" and "[REDACTED" in body["note"] and "[REDACTED" in body["github"]
    assert body["multi"].split("\n")[0] == "line one" and body["multi"].split("\n")[2] == "line three"
    red = json.loads(art.provenance)["redaction"]
    assert red["redacted_values"] >= 3 and "aws_access_key_id" in red["rules"] and "NOT detected" in red["limits"]
    # sha256 is of what is stored
    import hashlib
    assert hashlib.sha256(art.content.encode()).hexdigest() == art.sha256


def test_invalid_output_fails_closed_without_artifact(kenv):
    client, ids, h, Session, _, tasks = kenv
    r = run(client, ids["a"], h["admin_a"], tasks["a"], agent="bad_agent", key="key-art-00006")
    assert r.status_code == 201 and r.json()["status"] == "failed" and "OutputInvalid" in r.json()["error"]
    assert r.json()["output_refs"] == []
    assert artifacts(Session, organization_id=ids["a"]) == []


def test_sink_failure_fails_closed_and_does_not_poison_the_transaction(kenv, monkeypatch):
    client, ids, h, Session, _, tasks = kenv

    def boom(self, *a, **k):
        raise RuntimeError("db exploded")

    monkeypatch.setattr(ak.DbArtifactSink, "persist", boom)
    r = run(client, ids["a"], h["admin_a"], tasks["a"], agent="report_agent", key="key-art-00007")
    assert r.status_code == 201 and r.json()["status"] == "failed" and "OutputPersistenceFailed" in r.json()["error"]
    assert "db exploded" not in r.text and r.json()["output_refs"] == []
    assert artifacts(Session, organization_id=ids["a"]) == []
    db = Session()
    assert db.query(KernelAgentExecution).filter_by(status="failed").count() == 1   # failure itself is recorded
    db.close()


def test_whole_execution_write_rolls_back_on_partial_failure(kenv, monkeypatch):
    client, ids, h, Session, _, tasks = kenv
    real = ak.enqueue_outbox_event

    def boom(db, org, event_type, *a, **k):
        if event_type.endswith("completed.v1"):
            raise RuntimeError("outbox down")
        return real(db, org, event_type, *a, **k)

    monkeypatch.setattr(ak, "enqueue_outbox_event", boom)
    with pytest.raises(RuntimeError):
        run(client, ids["a"], h["admin_a"], tasks["a"], agent="report_agent", key="key-art-00008")
    db = Session()
    assert db.query(KernelAgentExecution).count() == 0 and db.query(ExecutionArtifact).count() == 0
    assert db.query(OutboxEvent).filter(OutboxEvent.event_type.like("aurora.agent.%")).count() == 0
    db.close()


def test_tenant_isolation_returns_404(kenv):
    client, ids, h, Session, _, tasks = kenv
    ex = run(client, ids["a"], h["admin_a"], tasks["a"], agent="report_agent", key="key-art-00009").json()
    (art,) = artifacts(Session, execution_id=ex["id"])
    b = ORG.format(ids["b"])
    assert client.get(b + f"/agent-executions/{ex['id']}/artifacts", headers=h["owner_b"]).status_code == 404
    assert client.get(b + f"/tasks/{tasks['a']}/artifacts", headers=h["owner_b"]).status_code == 404
    assert client.get(b + f"/tasks/{tasks['b']}/artifacts/{art.id}", headers=h["owner_b"]).status_code == 404
    assert client.get(b + f"/tasks/{tasks['a']}/verifications", headers=h["owner_b"]).status_code == 404
    assert client.get(b + f"/tasks/{tasks['a']}/plan", headers=h["owner_b"]).status_code == 404
    a = ORG.format(ids["a"])   # outsider on A's URL: not a member
    assert client.get(a + f"/agent-executions/{ex['id']}/artifacts", headers=h["owner_b"]).status_code == 404
    assert client.get(a + f"/tasks/{tasks['a']}/artifacts/{art.id}", headers=h["owner_b"]).status_code == 404


def test_restricted_content_needs_agents_manage(kenv):
    client, ids, h, Session, _, tasks = kenv
    ex = run(client, ids["a"], h["admin_a"], tasks["a"], agent="restricted_agent", key="key-art-00010").json()
    (art,) = artifacts(Session, execution_id=ex["id"])
    assert art.classification == "restricted"
    a = ORG.format(ids["a"])
    assert client.get(a + f"/tasks/{tasks['a']}/artifacts/{art.id}", headers=h["viewer_a"]).status_code == 403
    assert client.get(a + f"/tasks/{tasks['a']}/artifacts/{art.id}", headers=h["manager_a"]).status_code == 403
    assert client.get(a + f"/tasks/{tasks['a']}/artifacts/{art.id}", headers=h["admin_a"]).status_code == 200
    meta = client.get(a + f"/tasks/{tasks['a']}/artifacts", headers=h["viewer_a"]).json()["items"][0]
    assert "content" not in meta and meta["classification"] == "restricted"
    item = client.get(a + f"/agent-executions/{ex['id']}/artifacts", headers=h["viewer_a"]).json()["items"][0]
    assert item["content"] is None and item["content_withheld"] is True
    item = client.get(a + f"/agent-executions/{ex['id']}/artifacts", headers=h["owner_a"]).json()["items"][0]
    assert item["json"]["report"]["finding"] == "ok"


def test_plan_route_without_plan_and_artifact_404(kenv):
    client, ids, h, Session, _, tasks = kenv
    a = ORG.format(ids["a"])
    assert client.get(a + f"/tasks/{tasks['a']}/plan", headers=h["viewer_a"]).json() == {
        "task_id": tasks["a"], "plan": None, "steps": []}
    assert client.get(a + f"/tasks/{tasks['a']}/artifacts/nope", headers=h["viewer_a"]).status_code == 404
    assert client.get(a + "/tasks/99999/artifacts", headers=h["viewer_a"]).status_code == 404
    assert client.get(a + "/agent-executions/99999/artifacts", headers=h["viewer_a"]).status_code == 404


def test_approve_result_writes_verification_record_pass_and_fail(kenv):
    client, ids, h, Session, _, tasks = kenv
    ex = run(client, ids["a"], h["admin_a"], tasks["a"], agent="report_agent", key="key-art-00011").json()
    url = ORG.format(ids["a"]) + f"/agent-executions/{ex['id']}/approve-result"
    # denied: the requester cannot approve own run -> fail record, committed with the denial audit
    aid = _grant(client, ids, h, ex, requester="admin_a", decider="owner_a", key="key-appr-0011")
    assert client.post(url, json={"approval_id": aid}, headers=h["admin_a"]).status_code == 403
    db = Session()
    recs = list(db.execute(select(VerificationRecord).order_by(VerificationRecord.created_at)).scalars())
    assert [r.verdict for r in recs] == ["fail"] and "producer cannot approve" in recs[0].findings
    db.close()
    # allowed
    aid2 = _grant(client, ids, h, ex, requester="manager_a", decider="owner_a", key="key-appr-0012")
    assert client.post(url, json={"approval_id": aid2}, headers=h["manager_a"]).status_code == 200
    db = Session()
    recs = list(db.execute(select(VerificationRecord).order_by(VerificationRecord.created_at)).scalars())
    assert [r.verdict for r in recs] == ["fail", "pass"]
    ok = recs[-1]
    (art,) = artifacts(Session, execution_id=ex["id"])
    assert ok.subject_digest == ex["result_digest"].removeprefix("sha256:") and ok.artifact_id == art.id
    assert (ok.organization_id, ok.task_id, ok.execution_id, ok.verifier) == (ids["a"], tasks["a"], ex["id"],
                                                                                "human_approval")
    db.close()
    v = client.get(ORG.format(ids["a"]) + f"/tasks/{tasks['a']}/verifications", headers=h["viewer_a"]).json()["items"]
    assert [i["verdict"] for i in v] == ["fail", "pass"] and v[1]["evidence"]["approval_id"] == aid2
