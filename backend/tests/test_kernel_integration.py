"""Increment 3: aurora kernel integration (governed agent executions, typed principals, trust gate, outbox relay).

`env` runs on SQLite and, with TEST_DATABASE_URL, on real PostgreSQL.
"""
import re
from pathlib import Path

import pytest

from aurora.agent import Agent
from aurora.agent_contract import AgentManifest
from aurora.contracts import AgentResult
from aurora.platform_registry import ManifestRegistry
from aurora.principals import Principal
from aurora.taint import Provenance
from aurora.tool_gateway import ToolDefinition

from app.agent_kernel import AgentKernel, approve_execution_result, get_agent_kernel, mint_user_principal
from app.enterprise_core import TenantContext, verify_audit_chain
from app.api import app
from app.models import (
    EnterpriseApproval, EnterpriseAuditEvent, KernelAgentExecution, Membership, OutboxEvent, Task, User,
)
from app.outbox_relay import run_relay_loop
from app.problem import ProblemError
from tests.test_enterprise_core import BIND, env, post_approval  # noqa: F401  (env is a fixture)
from tests.test_enterprise_increment2 import FakeRedis

ORG = "/api/v1/organizations/{}"
RAN = []


class EchoAgent(Agent):
    agent_id, version = "echo_agent", "0.1.0"

    async def execute(self, task, context):
        RAN.append(self.agent_id)
        return AgentResult(output_refs=["ref:echo"], summary="ok")


class OldAgent(EchoAgent):
    agent_id, version = "old_agent", "0.1.0"          # catalog says 0.2.0


class IdleAgent(EchoAgent):
    agent_id = "idle_agent"                            # manifest only REGISTERED


class GhostAgent(EchoAgent):
    agent_id = "ghost_agent"                           # no manifest at all


class ToolAgent(Agent):
    agent_id, version = "tool_agent", "0.1.0"
    kernel = None

    async def execute(self, task, context):
        payload = task.constraints["payload"]
        if payload.get("via") == "gateway":
            org = int(context.session.request.context.tenant_id)
            self.kernel.tool_gateway(org).call(context.session, payload["tool"], {}, selected_by=Provenance.SYSTEM)
        else:
            context.session.use_tool(payload["tool"])
        return AgentResult(output_refs=["ref:tool"])


class NotesTool:
    def definition(self):
        return ToolDefinition(name="notes.read")

    def call(self, **kw):
        return "notes"


def _manifest(agent_id, version, tools=()):
    return AgentManifest(id=agent_id, name=agent_id, version=version, domain="engineering",
                         tool_permissions=list(tools))


def build_kernel():
    m = ManifestRegistry()
    for aid, ver, tools, stop in (("echo_agent", "0.1.0", (), "active"), ("old_agent", "0.2.0", (), "active"),
                                  ("idle_agent", "0.1.0", (), "registered"),
                                  ("tool_agent", "0.1.0", ("notes.read",), "active")):
        m.register(_manifest(aid, ver, tools), "service:registrar")
        if stop == "active":
            m.validate(aid, ver, "service:approver")
            m.approve(aid, ver, "service:approver")
            m.activate(aid, ver, "service:approver")
    tool_agent = ToolAgent()
    k = AgentKernel(m, [EchoAgent(), OldAgent(), IdleAgent(), GhostAgent(), tool_agent], tools=[NotesTool()])
    tool_agent.kernel = k
    return k


@pytest.fixture
def kenv(env):
    client, ids, h, Session = env
    kernel = build_kernel()
    app.dependency_overrides[get_agent_kernel] = lambda: kernel
    RAN.clear()
    db = Session()
    tasks = {}
    for name, org in (("a", ids["a"]), ("b", ids["b"])):
        uid = db.query(Membership).filter_by(company_id=org, role="owner").first().user_id
        from tests.task_state_helpers import make_task
        t = make_task(db, company_id=org, title=f"task {name}", status="approved", created_by=uid)
        tasks[name] = t.id
    db.commit()
    db.close()
    yield client, ids, h, Session, kernel, tasks


def run(client, org, hdrs, task, agent="echo_agent", key="run-key-00001", **extra):
    return client.post(ORG.format(org) + "/agent-executions",
                       json={"task_id": task, "agent_id": agent, **extra}, headers={**hdrs, "Idempotency-Key": key})


def audit_actions(Session, org):
    db = Session()
    try:
        return [r.action for r in db.query(EnterpriseAuditEvent).filter_by(organization_id=org)
                .order_by(EnterpriseAuditEvent.seq) if not r.action.startswith("authz.")]
    finally:
        db.close()


# ---------------------------------------------------------------------------------------- happy path + atomic events
def test_governed_run_records_audit_and_outbox_and_is_idempotent(kenv):
    client, ids, h, Session, _, tasks = kenv
    r = run(client, ids["a"], h["admin_a"], tasks["a"])
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "succeeded" and body["output_refs"][0] == "ref:echo" and len(body["output_refs"]) == 2 \
        and body["output_refs"][1].startswith("artifact:") and RAN == ["echo_agent"]
    assert body["result_digest"].startswith("sha256:") and body["agent_version"] == "0.1.0"
    replay = run(client, ids["a"], h["admin_a"], tasks["a"])
    assert replay.json() == body and replay.headers["idempotent-replay"] == "true" and RAN == ["echo_agent"]
    assert run(client, ids["a"], h["admin_a"], tasks["a"], agent="idle_agent").status_code == 422  # key reuse
    acts = audit_actions(Session, ids["a"])
    assert acts == ["agent.execution.started", "agent.execution.completed"]
    db = Session()
    ev = [(o.event_type, o.aggregate_id) for o in db.query(OutboxEvent).filter_by(organization_id=ids["a"])]
    assert ev == [("aurora.agent.execution.started.v1", str(body["id"])),
                  ("aurora.agent.execution.completed.v1", str(body["id"]))]
    assert verify_audit_chain(db, ids["a"])["valid"]
    db.close()
    relayed = FakeRedis()
    db = Session()
    from app.enterprise_core import relay_outbox_events_once
    assert relay_outbox_events_once(db, relayed) == 2
    db.close()


def test_events_audit_outbox_and_row_commit_in_one_transaction(kenv, monkeypatch):
    client, ids, h, Session, _, tasks = kenv
    import app.agent_kernel as ak
    real = ak.enqueue_outbox_event

    def boom(db, org, event_type, *a, **k):
        if event_type.endswith("completed.v1"):
            raise RuntimeError("outbox down")
        return real(db, org, event_type, *a, **k)

    monkeypatch.setattr(ak, "enqueue_outbox_event", boom)
    with pytest.raises(RuntimeError):
        run(client, ids["a"], h["admin_a"], tasks["a"])
    db = Session()
    assert db.query(KernelAgentExecution).count() == 0
    assert db.query(OutboxEvent).filter(OutboxEvent.event_type.like("aurora.agent.%")).count() == 0
    assert not [a for a in audit_actions(Session, ids["a"]) if a.startswith("agent.")]
    db.close()


# ---------------------------------------------------------------------------------------- refusals
def test_non_active_unregistered_and_version_mismatch_fail_closed(kenv):
    client, ids, h, Session, _, tasks = kenv
    r = run(client, ids["a"], h["admin_a"], tasks["a"], agent="idle_agent", key="key-idle-0001")
    assert r.status_code == 409 and r.json()["code"] == "agent_not_active"
    assert r.headers["content-type"].startswith("application/problem+json")
    r = run(client, ids["a"], h["admin_a"], tasks["a"], agent="ghost_agent", key="key-ghost-001")
    assert r.status_code == 409 and r.json()["code"] == "agent_not_registered"
    r = run(client, ids["a"], h["admin_a"], tasks["a"], agent="old_agent", key="key-old-00001")
    assert r.status_code == 409 and r.json()["code"] == "agent_version_mismatch"
    assert "no matching manifest" in r.json()["detail"] and "correlation_id=" in r.json()["detail"]   # generic (I2A-13)
    assert run(client, ids["a"], h["admin_a"], tasks["a"], agent="nope_agent", key="key-nope-0001").status_code == 404
    assert RAN == []  # no refused agent body ever executed
    db = Session()
    assert {x.status for x in db.query(KernelAgentExecution)} == {"blocked"}
    db.close()
    acts = audit_actions(Session, ids["a"])
    assert acts.count("agent.execution.refused") == 3 and "agent.execution.started" not in acts


def test_ungoverned_path_unreachable(kenv):
    client, ids, h, Session, kernel, tasks = kenv
    # 1. structurally: the only Orchestrator constructed in the backend is governed
    src = {p: p.read_text(encoding="utf-8") for p in Path("app").glob("*.py")}
    users = [p.name for p, t in src.items() if re.search(r"\bOrchestrator\(", t) and p.name != "agent_kernel.py"]
    assert users == []
    assert len(re.findall(r"Orchestrator\(", src[Path("app/agent_kernel.py")])) == 1
    assert "governance=gov" in src[Path("app/agent_kernel.py")]
    # 2. what the adapter builds is governed and bound to the manifest registry
    orch = kernel._orchestrator(Principal("user", "1", "1"), __import__("app.agent_kernel", fromlist=["x"]).CollectingSink())
    assert orch.governance is not None and orch.registry.manifests is kernel.manifests
    assert orch.governance.guard.require_requester_policy is True
    # 3. the API has no switch: an agent without an ACTIVE manifest is never executed
    r = client.post(ORG.format(ids["a"]) + "/agent-executions", headers={**h["admin_a"], "Idempotency-Key": "key-ungov-001"},
                    json={"task_id": tasks["a"], "agent_id": "ghost_agent", "governed": False})
    assert r.status_code == 422 and RAN == []


def test_task_must_be_runnable_and_in_org(kenv):
    client, ids, h, Session, _, tasks = kenv
    assert run(client, ids["b"], h["owner_b"], tasks["a"], key="key-xtask-001").status_code == 404  # other org's task
    db = Session()
    from tests.task_state_helpers import force_task_state
    force_task_state(db, tasks["a"], "pending")      # Phase 1: both status and journey_state, through the fixture helper
    db.commit(); db.close()
    r = run(client, ids["a"], h["admin_a"], tasks["a"], key="key-pend-0001")
    assert r.status_code == 409 and r.json()["code"] == "task_not_runnable"
    assert run(client, ids["a"], h["viewer_a"], tasks["a"], key="key-view-0001").status_code == 403


# ---------------------------------------------------------------------------------------- tools
def test_tool_outside_allow_list_refused_and_audited(kenv):
    client, ids, h, Session, kernel, tasks = kenv
    # (a) not in the context/manifest allow-list
    r = run(client, ids["a"], h["admin_a"], tasks["a"], agent="tool_agent", key="key-tool-0001",
            payload={"tool": "shell.exec"})
    assert r.status_code == 201 and r.json()["status"] == "failed" and "ToolNotAllowed" in r.json()["error"]
    # (b) permitted by manifest+context but not in the tenant allow-list (deny by default)
    r2 = run(client, ids["a"], h["admin_a"], tasks["a"], agent="tool_agent", key="key-tool-0002",
             permissions=["notes.read"], payload={"tool": "notes.read", "via": "gateway"})
    assert r2.json()["status"] == "failed"
    acts = audit_actions(Session, ids["a"])
    assert acts.count("agent.tool.denied") == 2 and acts.count("agent.execution.failed") == 2
    # (c) once the tenant allow-list admits it, the same call succeeds; other tenants stay denied
    kernel.set_tenant_tools(ids["a"], {"notes.read"}, Principal("service", "ops"))
    r3 = run(client, ids["a"], h["admin_a"], tasks["a"], agent="tool_agent", key="key-tool-0003",
             permissions=["notes.read"], payload={"tool": "notes.read", "via": "gateway"})
    assert r3.json()["status"] == "succeeded"
    assert kernel.tool_gateway(ids["a"]) is not kernel.tool_gateway(ids["b"])
    rb = run(client, ids["b"], h["owner_b"], tasks["b"], agent="tool_agent", key="key-tool-b001",
             permissions=["notes.read"], payload={"tool": "notes.read", "via": "gateway"})
    assert rb.json()["status"] == "failed"          # tenant B never got the allow-list entry
    # permissions beyond the manifest are refused before the agent starts
    r4 = run(client, ids["a"], h["admin_a"], tasks["a"], agent="tool_agent", key="key-tool-0004",
             permissions=["shell.exec"])
    assert r4.status_code == 409 and r4.json()["code"] == "permissions_outside_manifest"


# ---------------------------------------------------------------------------------------- tenant isolation + pagination
def test_tenant_isolation_and_cursor_pagination(kenv):
    client, ids, h, Session, _, tasks = kenv
    created = [run(client, ids["a"], h["admin_a"], tasks["a"], key=f"key-page-000{i}").json()["id"] for i in range(3)]
    run(client, ids["b"], h["owner_b"], tasks["b"], key="key-b-00000001")
    base = ORG.format(ids["a"]) + "/agent-executions"
    p1 = client.get(base + "?limit=2", headers=h["owner_a"]).json()
    assert [i["id"] for i in p1["items"]] == created[::-1][:2] and p1["next_cursor"]
    p2 = client.get(base + f"?limit=2&cursor={p1['next_cursor']}", headers=h["owner_a"]).json()
    assert [i["id"] for i in p2["items"]] == created[:1] and p2["next_cursor"] is None
    assert client.get(base + "/" + str(created[0]), headers=h["viewer_a"]).status_code == 200
    for hdr in (h["owner_b"],):  # outsider on A's URL: 404, never disclosed
        assert client.get(base, headers=hdr).status_code == 404
        assert client.get(base + "/" + str(created[0]), headers=hdr).status_code == 404
        assert run(client, ids["a"], hdr, tasks["a"], key="key-out-00001").status_code == 404
    # B's own listing and lookup of A's id
    assert len(client.get(ORG.format(ids["b"]) + "/agent-executions", headers=h["owner_b"]).json()["items"]) == 1
    assert client.get(ORG.format(ids["b"]) + f"/agent-executions/{created[0]}", headers=h["owner_b"]).status_code == 404
    assert client.get(base + "?cursor=bad", headers=h["owner_a"]).status_code == 400


# ---------------------------------------------------------------------------------------- principals
def test_principals_cannot_be_spoofed_via_body(kenv):
    client, ids, h, Session, _, tasks = kenv
    for extra in ({"requested_by": "user:999"}, {"principal": {"kind": "service", "id": "x"}},
                  {"tenant_id": str(ids["b"])}, {"kind": "agent"}):
        r = run(client, ids["a"], h["admin_a"], tasks["a"], key="key-spoof-0001", **extra)
        assert r.status_code == 422, extra
    r = run(client, ids["a"], h["admin_a"], tasks["a"], key="key-spoof-0002", payload={"requested_by": "user:999"})
    db = Session()
    admin = db.query(User).filter_by(email="admin_a@t.local").one()
    assert r.json()["requested_by"] == f"user:{admin.id}"
    row = db.get(KernelAgentExecution, r.json()["id"])
    assert (row.requested_by_kind, row.requested_by_id) == ("user", str(admin.id))
    db.close()


def test_principal_minting_is_from_authenticated_identity_only(kenv):
    _, ids, _, Session, _, _ = kenv
    db = Session()
    admin = db.query(User).filter_by(email="admin_a@t.local").one()
    p = mint_user_principal(TenantContext(ids["a"], admin, "admin", db))
    assert p == Principal("user", str(admin.id), str(ids["a"])) and p.kind == "user"
    db.close()


# ---------------------------------------------------------------------------------------- approval + trust gate
def _grant(client, ids, h, execution, requester="manager_a", decider="owner_a", key="key-appr-0001"):
    binding = {"operation": "agent.result.approve", "target_type": "agent_execution",
               "target_id": str(execution["id"]), "artifact_digest": execution["result_digest"],
               "policy_version": "iam.v1"}
    aid = client.post(ORG.format(ids["a"]) + "/approvals", json=binding,
                      headers={**h[requester], "Idempotency-Key": key}).json()["id"]
    assert client.post(ORG.format(ids["a"]) + f"/approvals/{aid}/grant", json=binding,
                       headers=h[decider]).status_code == 200
    return aid


def test_human_approval_consumed_with_binding_approves_result_once(kenv):
    client, ids, h, Session, _, tasks = kenv
    ex = run(client, ids["a"], h["admin_a"], tasks["a"]).json()
    aid = _grant(client, ids, h, ex)
    url = ORG.format(ids["a"]) + f"/agent-executions/{ex['id']}/approve-result"
    r = client.post(url, json={"approval_id": aid}, headers=h["manager_a"])   # run: admin_a, grant: owner_a
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["approval_id"] == aid and out["approved_at"] and out["approved_by_user_id"]
    db = Session()
    assert db.get(EnterpriseApproval, aid).consumed_at is not None
    db.close()
    acts = audit_actions(Session, ids["a"])
    assert "approval.consumed" in acts and "agent.execution.result_approved" in acts
    again = client.post(url, json={"approval_id": aid}, headers=h["manager_a"])
    assert again.status_code == 409  # already approved
    # extra identity fields in the body are rejected
    assert client.post(url, json={"approval_id": aid, "approved_by": "user:1"}, headers=h["manager_a"]).status_code == 422


def test_requester_cannot_approve_own_run_trust_gate_denies_and_approval_not_burned(kenv):
    client, ids, h, Session, _, tasks = kenv
    ex = run(client, ids["a"], h["admin_a"], tasks["a"]).json()
    aid = _grant(client, ids, h, ex, requester="admin_a", decider="owner_a")
    url = ORG.format(ids["a"]) + f"/agent-executions/{ex['id']}/approve-result"
    r = client.post(url, json={"approval_id": aid}, headers=h["admin_a"])  # admin_a started the run
    assert r.status_code == 403 and r.json()["code"] == "trust_gate_denied"
    assert "producer cannot approve" in r.json()["detail"]
    db = Session()
    assert db.get(EnterpriseApproval, aid).consumed_at is None
    assert db.get(KernelAgentExecution, ex["id"]).approved_at is None
    db.close()
    assert "agent.result_approval_denied" in audit_actions(Session, ids["a"])
    # wrong binding (other digest) cannot consume
    bad = {**BIND, "operation": "agent.result.approve", "target_type": "agent_execution", "target_id": str(ex["id"])}
    aid2 = client.post(ORG.format(ids["a"]) + "/approvals", json=bad,
                       headers={**h["admin_a"], "Idempotency-Key": "key-bad-00001"}).json()["id"]
    client.post(ORG.format(ids["a"]) + f"/approvals/{aid2}/grant", json=bad, headers=h["owner_a"])
    r = client.post(url, json={"approval_id": aid2}, headers=h["owner_a"])
    assert r.status_code == 409 and r.json()["code"] == "approval_binding_mismatch"


def test_agent_cannot_approve_its_own_result(kenv):
    client, ids, h, Session, kernel, tasks = kenv
    ex = run(client, ids["a"], h["admin_a"], tasks["a"]).json()
    aid = _grant(client, ids, h, ex)
    db = Session()
    owner = db.query(User).filter_by(email="owner_a@t.local").one()
    ctx = TenantContext(ids["a"], owner, "owner", db)
    row = db.get(KernelAgentExecution, ex["id"])
    for agent_principal in (Principal("agent", "echo_agent", str(ids["a"])), Principal("agent", "someone_else")):
        with pytest.raises(ProblemError) as e:
            approve_execution_result(db, kernel, ctx, row, aid, approver=agent_principal)
        assert e.value.status_code == 403 and e.value.code == "self_approval_forbidden"
    assert db.get(EnterpriseApproval, aid).consumed_at is None
    db.close()
    # through the API the approver is always the authenticated user; an agent id in the body is rejected
    url = ORG.format(ids["a"]) + f"/agent-executions/{ex['id']}/approve-result"
    assert client.post(url, json={"approval_id": aid, "approver": "agent:echo_agent"}, headers=h["owner_a"]).status_code == 422


def test_gate_denies_when_evidence_does_not_match(kenv):
    from app.agent_kernel import ApprovalEvidence
    _, ids, _, _, kernel, _ = kenv
    p, d = Principal("user", "5", str(ids["a"])), "sha256:" + "a" * 64
    op = "agent.result.approve"
    good = ApprovalEvidence("x", op, "granted", 9, 8, 5, 5, d, frozenset({7}))
    assert kernel.evaluate_approval(p, ("agent:echo_agent", "user:7"), d, good).allowed
    for bad in (ApprovalEvidence("x", op, "pending", 9, 8, 5, 5, d), ApprovalEvidence("x", op, "granted", None, 8, 5, 5, d),
                ApprovalEvidence("x", op, "granted", 5, 8, 5, 5, d),                # grantor == approver
                ApprovalEvidence("x", op, "granted", 7, 8, 5, 5, d, frozenset({7})),   # producer granted
                ApprovalEvidence("x", op, "granted", 9, 8, 5, 5, d, frozenset({5})),   # producer approves
                ApprovalEvidence("x", "other.op", "granted", 9, 8, 5, 5, d),
                ApprovalEvidence("x", op, "granted", 9, 8, 6, 5, d),
                ApprovalEvidence("x", op, "granted", 9, 8, 5, 5, "sha256:" + "b" * 64)):
        assert not kernel.evaluate_approval(p, ("agent:echo_agent",), d, bad).allowed


# ---------------------------------------------------------------------------------------- outbox relay loop
def test_relay_loop_backoff_idle_and_graceful_stop(kenv):
    client, ids, h, Session, _, tasks = kenv
    run(client, ids["a"], h["admin_a"], tasks["a"])

    class Flaky(FakeRedis):
        fails = 2

        def xadd(self, stream, fields, **kw):
            if self.fails:
                self.fails -= 1
                raise ConnectionError("redis down")
            super().xadd(stream, fields, **kw)

    redis, delays, state = Flaky(), [], {"n": 0}

    def stop():
        state["n"] += 1
        return state["n"] > 5

    run_relay_loop(Session, redis, stop, idle_seconds=0.5, max_backoff=30, sleep=delays.append)
    assert delays[:2] == [1, 2] and delays[2:] and set(delays[2:]) == {0.5}      # exponential backoff, reset, then idle
    assert [f["event_type"] for _, f in redis.sent] == ["aurora.agent.execution.started.v1",
                                                         "aurora.agent.execution.completed.v1"]
    db = Session()
    assert db.query(OutboxEvent).filter(OutboxEvent.published_at.is_(None)).count() == 0
    db.close()
    # already-stopped loop does nothing
    run_relay_loop(Session, FakeRedis(), lambda: True, sleep=delays.append)


def test_default_kernel_runs_real_catalog_agent_governed(kenv, monkeypatch):
    """Catalog manifests (0.2.0) now match the runtime agents, so governed lookup succeeds end to end."""
    client, ids, h, Session, _, tasks = kenv
    import app.agent_kernel as ak
    monkeypatch.setenv("AURORA_KERNEL_STORE", "memory")   # the default store is PostgreSQL when DATABASE_URL is; this test uses in-memory
    monkeypatch.setenv("AURORA_AGENT_CATALOG", str(Path(__file__).resolve().parents[2] / "aurora" / "agent_catalog.json"))
    real = ak.build_default_kernel()
    app.dependency_overrides[get_agent_kernel] = lambda: real
    r = run(client, ids["a"], h["admin_a"], tasks["a"], agent="requirements", key="key-real-0001",
            payload={"requirements": [{"statement": "Must log in"}]})
    assert r.status_code == 201 and r.json()["status"] == "succeeded" and r.json()["agent_version"] == "0.2.0", r.text
