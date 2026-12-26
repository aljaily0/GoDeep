"""Increment 4: verifier findings I3B-1..I3B-7, I2B-10, I2A-13 and the legacy agent endpoint gate.

`kenv` runs on SQLite and (with TEST_DATABASE_URL) PostgreSQL; `pg_*` tests need PostgreSQL.
"""
import asyncio
import threading
import time
import uuid
from datetime import timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from aurora.agent import Agent
from aurora.agent_contract import AgentManifest, ExecutionLimits
from aurora.contracts import AgentResult
from aurora.platform_registry import ManifestRegistry

import app.agent_kernel as agent_kernel
from app.agent_kernel import AgentKernel
from app.api import app
from app.config import settings
from app.enterprise_core import (
    RELAY_LOCK_KEY, RELAY_MAX_ATTEMPTS, enforce_rls_role, is_strict_environment, relay_outbox_events_once,
    rls_policy_problems,
)
from app.models import AuditLog, IdempotencyRecord, Membership, OutboxEvent, Task, now_utc
from app.tasks_api import TaskCreateIn
from tests.test_enterprise_core import BIND, env, post_approval  # noqa: F401  (env is a fixture)
from tests.test_enterprise_increment2 import FakeRedis, create_task
from tests.test_kernel_integration import ORG, kenv, run, _grant  # noqa: F401  (kenv is a fixture)

OP = "agent.result.approve"
RAN = []


def _binding(ex):
    return {"operation": OP, "target_type": "agent_execution", "target_id": str(ex["id"]),
            "artifact_digest": ex["result_digest"], "policy_version": "iam.v1"}


def _post(client, org, hdrs, path, body, key=None):
    return client.post(ORG.format(org) + path, json=body, headers={**hdrs, **({"Idempotency-Key": key} if key else {})})


# ------------------------------------------------------------------------------------------------------- I3B-1
def test_i3b1_producer_cannot_grant_and_grantor_cannot_consume(kenv):
    client, ids, h, Session, _, tasks = kenv
    # (a) the run's requester (owner_a) must not grant an approval for its own result
    ex = run(client, ids["a"], h["owner_a"], tasks["a"]).json()
    aid = _post(client, ids["a"], h["admin_a"], "/approvals", _binding(ex), "key-i3b1-0001").json()["id"]
    r = _post(client, ids["a"], h["owner_a"], f"/approvals/{aid}/grant", _binding(ex))
    assert r.status_code == 403 and r.json()["code"] == "producer_cannot_grant"
    db = Session()
    assert db.query(OutboxEvent).filter_by(event_type="aurora.approval.granted.v1").count() == 0
    db.close()
    # (b) the grantor cannot also be the consumer: approval is not burned, a different human can still approve
    ex2 = run(client, ids["a"], h["admin_a"], tasks["a"], key="run-key-i3b102").json()
    aid2 = _post(client, ids["a"], h["manager_a"], "/approvals", _binding(ex2), "key-i3b1-0002").json()["id"]
    assert _post(client, ids["a"], h["owner_a"], f"/approvals/{aid2}/grant", _binding(ex2)).status_code == 200
    url = f"/agent-executions/{ex2['id']}/approve-result"
    r = _post(client, ids["a"], h["owner_a"], url, {"approval_id": aid2})
    assert r.status_code == 403 and r.json()["code"] == "trust_gate_denied" and "grantor and approver" in r.json()["detail"]
    r = _post(client, ids["a"], h["admin_a"], url, {"approval_id": aid2})            # producer consuming
    assert r.status_code == 403 and r.json()["code"] == "trust_gate_denied"
    assert _post(client, ids["a"], h["manager_a"], url, {"approval_id": aid2}).status_code == 200


# ------------------------------------------------------------------------------------------------------- I3B-2
def test_i3b2_generic_consume_cannot_burn_agent_result_approval(kenv):
    client, ids, h, Session, _, tasks = kenv
    ex = run(client, ids["a"], h["admin_a"], tasks["a"]).json()
    aid = _grant(client, ids, h, ex)
    r = _post(client, ids["a"], h["admin_a"], f"/approvals/{aid}/consume", _binding(ex))
    assert r.status_code == 403 and r.json()["code"] == "operation_reserved"
    assert _post(client, ids["a"], h["manager_a"], f"/agent-executions/{ex['id']}/approve-result",
                 {"approval_id": aid}).status_code == 200


# ------------------------------------------------------------------------------------------------------- I3B-3
class SlowAgent(Agent):
    agent_id, version = "slow_agent", "0.1.0"

    async def execute(self, task, context):
        RAN.append(self.agent_id)
        await asyncio.sleep(1.0)
        return AgentResult(output_refs=["ref:slow"])


def _slow_kernel():
    m = ManifestRegistry()
    m.register(AgentManifest(id="slow_agent", name="s", version="0.1.0", domain="engineering"), "service:registrar")
    for step in ("validate", "approve", "activate"):
        getattr(m, step)("slow_agent", "0.1.0", "service:approver")
    return AgentKernel(m, [SlowAgent()])


def test_i3b3_pg_concurrent_identical_requests_run_the_agent_once(kenv):
    client, ids, h, Session, _, tasks = kenv
    if Session.kw["bind"].dialect.name != "postgresql":
        pytest.skip("needs real concurrent connections")
    k = _slow_kernel()
    app.dependency_overrides[agent_kernel.get_agent_kernel] = lambda: k
    RAN.clear()
    out, barrier = [], threading.Barrier(2)

    def go():
        barrier.wait()
        out.append(run(client, ids["a"], h["admin_a"], tasks["a"], agent="slow_agent", key="same-key-0001"))
    ts = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in ts]; [t.join(60) for t in ts]
    assert RAN == ["slow_agent"], RAN                                   # the agent body ran exactly once
    codes = sorted(r.status_code for r in out)
    assert codes[0] == 201 and codes[1] in (201, 409), codes            # loser: 409 in progress (or replay if late)
    assert any(r.status_code == 409 and r.json()["code"] == "idempotency_in_progress" for r in out) or codes == [201, 201]
    assert run(client, ids["a"], h["admin_a"], tasks["a"], agent="slow_agent", key="same-key-0001").headers["idempotent-replay"] == "true"
    assert RAN == ["slow_agent"]


def test_i3b3_reservation_in_progress_stale_takeover_and_release(kenv):
    client, ids, h, Session, kernel, tasks = kenv
    body = {"task_id": tasks["a"], "agent_id": "echo_agent", "permissions": [], "payload": {}}
    from app.enterprise_core import request_fingerprint
    uid = Session().query(Membership).filter_by(company_id=ids["a"], role="admin").first().user_id
    db = Session()
    db.add(IdempotencyRecord(organization_id=ids["a"], user_id=uid, scope="agent_executions.run", key="pending-key-01",
                             request_hash=request_fingerprint(body), response_status=0, response_body="{}"))
    db.commit()
    RAN.clear()
    r = run(client, ids["a"], h["admin_a"], tasks["a"], key="pending-key-01")
    assert r.status_code == 409 and r.json()["code"] == "idempotency_in_progress"
    rec = db.query(IdempotencyRecord).filter_by(key="pending-key-01").one()
    rec.created_at = now_utc() - timedelta(hours=1)               # crashed request: stale reservation is taken over
    db.commit()
    r = run(client, ids["a"], h["admin_a"], tasks["a"], key="pending-key-01")
    assert r.status_code == 201
    db.expire_all()
    assert db.query(IdempotencyRecord).filter_by(key="pending-key-01").one().response_status == 201
    # a failure before the run (task not found) releases the reservation instead of wedging the key
    assert run(client, ids["a"], h["admin_a"], 999999, key="missing-task-01").status_code == 404
    assert db.query(IdempotencyRecord).filter_by(key="missing-task-01").count() == 0
    db.close()


# ------------------------------------------------------------------------------------------------------- I3B-4/5
def _enqueue(db, org, n, **over):
    rows = []
    for i in range(n):
        rows.append(OutboxEvent(id=str(uuid.uuid4()), organization_id=org, event_type="aurora.t.e.v1",
                                aggregate_type="t", aggregate_id=str(i), payload="{}", created_at=now_utc() + timedelta(milliseconds=i), **over))
    db.add_all(rows); db.commit()
    return [r.id for r in rows]


class PoisonRedis(FakeRedis):
    def __init__(self, poison_ids=(), exc=ValueError("bad"), fail=False):
        super().__init__(); self.poison, self.exc, self.fail = set(poison_ids), exc, fail

    def xadd(self, stream, fields, **kw):
        if self.fail or fields["event_id"] in self.poison:
            raise self.exc
        super().xadd(stream, fields, **kw)


def test_i3b5_poison_event_is_dead_lettered_and_does_not_block_others(kenv):
    client, ids, h, Session, _, _ = kenv
    db = Session()
    first, second, third = _enqueue(db, ids["a"], 3)
    fake = PoisonRedis(poison_ids=[first])
    for _ in range(RELAY_MAX_ATTEMPTS - 1):                                  # order is preserved while retries remain
        with pytest.raises(ValueError):
            relay_outbox_events_once(db, fake)
        assert fake.sent == []
    assert relay_outbox_events_once(db, fake) == 2                         # 5th failure dead-letters it, rest flows
    assert [f["event_id"] for _, f in fake.sent] == [second, third]
    row = db.get(OutboxEvent, first)
    db.refresh(row)
    assert row.dead_lettered_at is not None and row.attempts == RELAY_MAX_ATTEMPTS and row.published_at is None
    assert relay_outbox_events_once(db, fake) == 0                          # dead letters are skipped for good
    db.close()


def test_i3b5_transient_redis_errors_never_count_against_events(kenv):
    client, ids, h, Session, _, _ = kenv
    db = Session()
    (eid,) = _enqueue(db, ids["a"], 1)
    down = PoisonRedis(fail=True, exc=ConnectionError("redis down"))
    for _ in range(RELAY_MAX_ATTEMPTS + 3):
        with pytest.raises(ConnectionError):
            relay_outbox_events_once(db, down)
    db.expire_all()
    assert db.get(OutboxEvent, eid).attempts == 0 and db.get(OutboxEvent, eid).dead_lettered_at is None
    assert relay_outbox_events_once(db, FakeRedis()) == 1
    db.close()


def test_i3b5_pg_relay_orders_by_database_sequence_not_wall_clock(kenv):
    client, ids, h, Session, _, _ = kenv
    if Session.kw["bind"].dialect.name != "postgresql":
        pytest.skip("sequence ordering is PostgreSQL")
    db = Session()
    a, b = _enqueue(db, ids["a"], 1)[0], None
    # b is enqueued later (higher seq) by a host whose clock is BEHIND: older created_at
    row = OutboxEvent(id=str(uuid.uuid4()), organization_id=ids["a"], event_type="aurora.t.e.v1", aggregate_type="t",
                      aggregate_id="late", payload="{}", created_at=now_utc() - timedelta(hours=1))
    db.add(row); db.commit()
    fake = FakeRedis()
    assert relay_outbox_events_once(db, fake) == 2
    assert [f["event_id"] for _, f in fake.sent] == [a, row.id]            # commit/insert order, not created_at
    db.close()


def test_i3b4_pg_relay_stops_when_lock_connection_dies_and_leaks_no_lock(kenv):
    client, ids, h, Session, _, _ = kenv
    engine = Session.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("advisory locks are PostgreSQL")
    db = Session()
    ids_ = _enqueue(db, ids["a"], 3)

    class KillLockRedis(FakeRedis):
        def xadd(self, stream, fields, **kw):
            super().xadd(stream, fields, **kw)
            if len(self.sent) == 1:           # the lock-holding backend dies (network drop / failover / admin kill)
                with engine.connect() as c:
                    pid = c.execute(text("SELECT pid FROM pg_locks WHERE locktype='advisory' AND objid=:k"),
                                    {"k": RELAY_LOCK_KEY}).scalar()
                    assert pid is not None
                    c.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})
                time.sleep(0.3)

    fake = KillLockRedis()
    with pytest.raises(Exception):
        relay_outbox_events_once(db, fake)
    assert len(fake.sent) == 1                       # relay 1 stopped publishing after losing its lock
    with engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND objid=:k"),
                         {"k": RELAY_LOCK_KEY}).scalar() == 0
    fake2 = FakeRedis()
    assert relay_outbox_events_once(db, fake2) == 2  # the prefix was marked; the next relay publishes the rest, once
    assert [f["event_id"] for _, f in fake.sent + fake2.sent] == ids_
    db.close()


def test_i3b4_pg_unlock_failure_invalidates_connection(kenv, monkeypatch):
    client, ids, h, Session, _, _ = kenv
    engine = Session.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("advisory locks are PostgreSQL")
    db = Session()
    _enqueue(db, ids["a"], 1)
    from sqlalchemy.engine import Connection
    real = Connection.execute

    def flaky(self, stmt, *a, **kw):
        if "pg_advisory_unlock" in str(stmt):
            raise RuntimeError("injected unlock failure")
        return real(self, stmt, *a, **kw)
    monkeypatch.setattr(Connection, "execute", flaky)
    assert relay_outbox_events_once(db, FakeRedis()) == 1
    monkeypatch.undo()
    with engine.connect() as c:    # the connection holding the lock was discarded, so the lock is gone
        assert c.execute(text("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND objid=:k"),
                         {"k": RELAY_LOCK_KEY}).scalar() == 0
    db.close()


# ------------------------------------------------------------------------------------------------------- I3B-6
@pytest.mark.parametrize("name,strict", [("production", True), (" production", True), ("PROD", True), ("staging", True),
                                         ("live", True), ("prd", True), ("", True), (None, True),
                                         ("test", False), ("development", False), ("Local", False), ("dev", False)])
def test_i3b6_only_explicit_environments_are_relaxed(name, strict):
    assert is_strict_environment(name) is strict


def test_i3b6_unreachable_database_fails_closed_unless_relaxed():
    dead = create_engine("postgresql+psycopg://u:p@127.0.0.1:1/db", connect_args={"connect_timeout": 2})
    with pytest.raises(RuntimeError, match="fail closed"):
        enforce_rls_role(dead, "production")
    with pytest.raises(RuntimeError):
        enforce_rls_role(dead, "staging")
    assert enforce_rls_role(dead, "development") == []        # relaxed: warning only
    dead.dispose()


def test_i3b6_pg_superuser_refused_in_staging_and_policies_are_checked(kenv):
    client, ids, h, Session, _, _ = kenv
    engine = Session.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL only")
    with engine.connect() as c:
        if not c.execute(text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")).scalar():
            pytest.skip("test login is not a superuser")
        assert rls_policy_problems(c) == []
    for env_name in ("staging", " production", "live"):
        with pytest.raises(RuntimeError):
            enforce_rls_role(engine, env_name)
    with engine.begin() as c:
        c.execute(text("ALTER TABLE tasks NO FORCE ROW LEVEL SECURITY"))
    try:
        with engine.connect() as c:
            assert rls_policy_problems(c) == ["rls_not_forced:tasks"]
    finally:
        with engine.begin() as c:
            c.execute(text("ALTER TABLE tasks FORCE ROW LEVEL SECURITY"))


# ------------------------------------------------------------------------------------------------------- I3B-7
class StepAgent(Agent):
    agent_id, version = "step_agent", "0.1.0"

    async def execute(self, task, context):
        for _ in range(2):
            context.session.step()
        return AgentResult(output_refs=["ref:step"])


def _step_kernel():
    m = ManifestRegistry()
    m.register(AgentManifest(id="step_agent", name="s", version="0.1.0", domain="engineering",
                             resource_limits=ExecutionLimits(max_steps=3)), "service:registrar")
    for step in ("validate", "approve", "activate"):
        getattr(m, step)("step_agent", "0.1.0", "service:approver")
    return AgentKernel(m, [StepAgent()])


def test_i3b7_per_task_ledger_survives_across_runs(kenv):
    client, ids, h, Session, _, tasks = kenv
    k = _step_kernel()
    app.dependency_overrides[agent_kernel.get_agent_kernel] = lambda: k
    statuses = [run(client, ids["a"], h["admin_a"], tasks["a"], agent="step_agent", key=f"step-key-{i:04d}").json()
                .get("status") for i in range(5)]
    assert statuses[0] == "succeeded" and "failed" in statuses[1:3], statuses   # cap 3 steps, 2 per run: shared account
    assert k._guards[str(ids["a"])] is k._guard(str(ids["a"]))                 # one long-lived guard per tenant


def test_i3b7_tenant_budget_spans_tasks_but_not_tenants(kenv, monkeypatch):
    client, ids, h, Session, _, tasks = kenv
    monkeypatch.setenv("AURORA_TENANT_MAX_STEPS", "3")
    m = ManifestRegistry()
    m.register(AgentManifest(id="step_agent", name="s", version="0.1.0", domain="engineering"), "service:registrar")
    for step in ("validate", "approve", "activate"):
        getattr(m, step)("step_agent", "0.1.0", "service:approver")
    k = AgentKernel(m, [StepAgent()])
    app.dependency_overrides[agent_kernel.get_agent_kernel] = lambda: k
    db = Session()
    uid = db.query(Membership).filter_by(company_id=ids["a"], role="owner").first().user_id
    from tests.task_state_helpers import make_task
    extra = [make_task(db, company_id=ids["a"], title=f"more {i}", status="approved", created_by=uid) for i in range(3)]
    db.commit()
    got = [run(client, ids["a"], h["admin_a"], t.id, agent="step_agent", key=f"tb-key-{t.id:05d}").json()["status"]
           for t in extra]                                                # different task ids each time
    assert got[0] == "succeeded" and "failed" in got[1:], got
    # tenant B has its own budget: its first run still succeeds
    assert run(client, ids["b"], h["owner_b"], tasks["b"], agent="step_agent", key="tb-key-b0001").json()["status"] == "succeeded"
    db.close()


# ------------------------------------------------------------------------------------------------ I2B-10 / I2A-13
def test_i2b10_blank_title_rejected_and_titles_stripped(kenv):
    client, ids, h, Session, _, _ = kenv
    with pytest.raises(ValidationError):
        TaskCreateIn(title="   ")
    assert TaskCreateIn(title="  ab  ").title == "ab"
    assert create_task(client, ids["a"], h["admin_a"], key="blank-title-01", title="   ").status_code == 422
    r = create_task(client, ids["a"], h["admin_a"], key="blank-title-02", title="  padded title  ")
    assert r.status_code == 201 and r.json()["title"] == "padded title"


class LeakyAgent(Agent):
    agent_id, version = "leaky_agent", "0.1.0"

    async def execute(self, task, context):
        raise RuntimeError("password=hunter2 host=db.internal")


def test_i2a13_api_returns_generic_error_with_correlation_id(kenv):
    client, ids, h, Session, _, tasks = kenv
    m = ManifestRegistry()
    m.register(AgentManifest(id="leaky_agent", name="l", version="0.1.0", domain="engineering"), "service:registrar")
    for step in ("validate", "approve", "activate"):
        getattr(m, step)("leaky_agent", "0.1.0", "service:approver")
    class IdleAgent(LeakyAgent):
        agent_id = "idle_agent"
    m.register(AgentManifest(id="idle_agent", name="i", version="0.1.0", domain="engineering"), "service:registrar")
    k = AgentKernel(m, [LeakyAgent(), IdleAgent()])
    app.dependency_overrides[agent_kernel.get_agent_kernel] = lambda: k
    r = run(client, ids["a"], h["admin_a"], tasks["a"], agent="leaky_agent", key="leaky-key-0001")
    body = r.json()
    assert body["status"] == "failed" and "hunter2" not in r.text and "db.internal" not in r.text
    assert "RuntimeError" in body["error"] and "correlation_id=" in body["error"]
    db = Session()
    from app.models import EnterpriseAuditEvent
    assert not any("hunter2" in (e.details or "") for e in db.query(EnterpriseAuditEvent))
    db.close()
    refused = run(client, ids["a"], h["admin_a"], tasks["a"], agent="idle_agent", key="idle-key-00001")
    assert refused.status_code == 409 and "correlation_id=" in refused.json()["detail"]
    assert "NotExecutableError" not in refused.text


# ------------------------------------------------------------------------------------------ legacy ungoverned run
def test_legacy_agent_run_is_gated_in_production_and_audited(kenv, monkeypatch):
    client, ids, h, Session, _, _ = kenv
    url = f"/api/companies/{ids['a']}/agents/1/run"
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "allow_legacy_agent_run", None)
    r = client.post(url, json={"goal": "make a plan please"}, headers=h["owner_a"])
    assert r.status_code == 403
    db = Session()
    assert db.query(AuditLog).filter_by(company_id=ids["a"], action="agent.legacy_run_denied").count() == 1
    monkeypatch.setattr(settings, "environment", "development")
    r = client.post(url, json={"goal": "make a plan please"}, headers=h["owner_a"])
    assert r.status_code == 404                           # allowed outside production (no such agent), and audited
    assert db.query(AuditLog).filter_by(company_id=ids["a"], action="agent.legacy_run_attempt").count() == 1
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "allow_legacy_agent_run", True)   # explicit override
    assert client.post(url, json={"goal": "make a plan please"}, headers=h["owner_a"]).status_code == 404
    db.close()
