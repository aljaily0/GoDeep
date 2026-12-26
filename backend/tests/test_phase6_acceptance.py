"""Phase 6 acceptance scenarios A-H (integration, eventing, orchestration).

REAL components in every scenario: the durable workflow engine (InProcessWorkflowEngine on PgWorkflowHistoryStore), the transactional
outbox (enqueue_outbox_event, aggregate_seq), the relay, the event consumer (inbox + cursors + poison stream), the kernel kill switch,
the AI gateway (retries / fallback / egress policy), the HTTP API with IAM, audit chain and RLS (PostgreSQL variants).
Only what is EXTERNAL is simulated, and each test says so in its docstring ("SIMULATED: ..."): Redis (FakeStreamRedis), Docker / the
sandbox (FakeDocker), AI providers (stub adapters behind the real gateway) and process death (a BaseException / new objects).
"""
import dataclasses
import json
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

import app.agent_kernel as ak
import app.software_worker as sw_worker
from aurora.ai_gateway.contracts import ErrorCategory, Pricing, ProviderError
from aurora.contracts import utc_now
from aurora.workflow import (ACT_ATTEMPT_FAILED, ACT_STARTED, SCHEDULED, WF_HALTED, AdvanceStatus, verify_history)

from app import ai_gateway_service as gw_svc
from app import engineering_execution_service as exe
from app import engineering_service as svc
from app.agent_kernel import AgentKernel, mint_service_principal
from app.api import app as fastapi_app
from app.config import settings
from app.enterprise_core import relay_outbox_events_once, set_rls_org
from app.event_consumer import EventConsumer
from app.event_contracts import CONTRACTS, build_envelope
from app.models import (AIModelApproval, ConsumerAggregateCursor, EnterpriseAuditEvent, KernelAgentExecution, OutboxEvent,
                        ProcessedEvent, SoftwareProject, SoftwareTask, SoftwareTaskRun, Task, TaskEvent, User,
                        VerificationRecord)
from tests.engineering_helpers import (allow_engineering, journey, register, submit, usage_rows)  # noqa: F401
from tests.engineering_helpers import sw, env, eng  # noqa: F401
from tests.event_helpers import FakeStreamRedis, make_event
from tests.test_ai_gateway_integration import KEY, SECRET_TEXT
from tests.test_engineering_execution_flow import (  # noqa: F401
    EXEC_EVENT_ORDER, Crash, allow_exec, approve_plan, approved, artifacts, exec_ops, exec_of, exec_request, jny, kill, make_git_repo,
    manual, ops_of, p3, register_exec, repo_fingerprint, rt_for, run_by_hand, start, state, submit_task, x)
from tests.test_persistence_increment4 import _make_app_role
from aurora.platform_registry import ManifestRegistry  # noqa: F401
from aurora.trust_deploy import InMemorySecretStore

TRACE = "0af7651916cd43dd8448eb211c80319c"
TRACEPARENT = f"00-{TRACE}-b7ad6b7169203331-01"
STREAM = "aurora:events"
POISON = "aurora:events:poison"


# ------------------------------------------------------------------------------------------------------------ helpers
def is_subsequence(expected, actual):
    it = iter(actual)
    return all(any(e == a for a in it) for e in expected)


def outbox_groups(Session, org):
    with Session() as db:  # read helpers close their session: an open read transaction blocks the PG teardown TRUNCATE
        rows = db.execute(select(OutboxEvent).where(OutboxEvent.organization_id == org).order_by(
            OutboxEvent.aggregate_type, OutboxEvent.aggregate_id, OutboxEvent.aggregate_seq)).scalars().all()
    groups = {}
    for r in rows:
        groups.setdefault((r.aggregate_type, r.aggregate_id), []).append(r)
    return groups


def assert_contiguous(groups):
    assert groups
    for key, rows in groups.items():
        assert [r.aggregate_seq for r in rows] == list(range(1, len(rows) + 1)), key


def audit_rows(Session, org):
    with Session() as db:
        return db.execute(select(EnterpriseAuditEvent).where(EnterpriseAuditEvent.organization_id == org)
                          .order_by(EnterpriseAuditEvent.seq)).scalars().all()


def history_of(x, tid, ex_id, rt=None):
    rt = rt or rt_for(x)
    return exe.build_engine(rt, x.ids["a"]).store.read(exe.instance_id(tid, ex_id))


def hist_summary(events):
    """name by activity seq, and the ACT_STARTED events as (name, attempt, worker)."""
    names = {e.data["seq"]: e.data["name"] for e in events if e.type == SCHEDULED}
    started = [(names[e.data["seq"]], e.data["attempt"], e.data["worker"]) for e in events if e.type == ACT_STARTED]
    return names, started


class Recorder:
    """Consumer handler (the 'side effect'): records every call."""

    def __init__(self):
        self.calls = []

    def __call__(self, db, envelope):
        self.calls.append(envelope.event_id)


def all_handlers(rec):
    return {t: rec for t in CONTRACTS}


def new_consumer(Session, redis, rec, name="acceptance-consumer", **kw):
    kw.setdefault("claim_min_idle_ms", 0)
    return EventConsumer(redis, Session, name=name, handlers=all_handlers(rec), stream=STREAM, **kw)


def relay_all(Session, redis, limit=100):
    total = 0
    while True:
        db = Session()
        n = relay_outbox_events_once(db, redis, limit=limit)
        db.close()
        total += n
        if n == 0:
            return total


def drain(consumer, rounds=20):
    out = {}
    for _ in range(rounds):
        r = consumer.run_once()
        if not r:
            break
        for k, v in r.items():
            out[k] = out.get(k, 0) + v
    return out


def inbox_rows(Session, name=None):
    with Session() as db:
        rows = db.execute(select(ProcessedEvent)).scalars().all()
    return [r for r in rows if name is None or r.consumer_name == name]


def cursors(Session, name):
    with Session() as db:
        return {(c.organization_id, c.aggregate_type, c.aggregate_id): c.last_seq
                for c in db.execute(select(ConsumerAggregateCursor)).scalars() if c.consumer_name == name}


# ================================================================================================================ A
def test_a_normal_enterprise_workflow_end_to_end(x):
    """Scenario A. REAL: API + IAM, analysis and execution workflows on the durable engine, task journey, outbox, relay, audit chain,
    execution identity. SIMULATED: Docker/sandbox (FakeDocker: containers 'pass'), the AI model (stub provider behind the real
    gateway), Redis (FakeStreamRedis, used only to publish the outbox in order). External systems cannot run in CI."""
    a = x.ids["a"]
    cid = "corr-p6-acceptance-A-0001"
    hd = lambda who, key=None: {**x.h[who], "X-Correlation-ID": cid, "traceparent": TRACEPARENT,   # noqa: E731
                                **({"Idempotency-Key": key} if key else {})}
    allow_exec(x)
    rid = register_exec(x)
    # task created -> engineering analysis / plan
    r = x.client.post(x.url("/requests"), json={"repository_id": rid, "title": "Fix add", "request": "Please fix the add function."},
                      headers=hd("admin_a", "key-acc-a-request-1"))
    assert r.status_code == 202, r.text
    tid = r.json()["task_id"]
    j = p3(x, tid)
    assert j["task"]["journey_state"] == "AWAITING_APPROVAL" and j["plan"]["verification"]["verdict"] == "pass"
    # approval
    v, dg = j["plan"]["version"], j["plan"]["plan_digest"]
    ok = x.client.post(x.url(f"/tasks/{tid}/plans/{v}/approve"), json={"plan_digest": dg, "reason": "looks right"}, headers=hd("manager_a"))
    assert ok.status_code == 200 and ok.json()["task"]["journey_state"] == "APPROVED", ok.text
    er = x.client.post(x.url(f"/tasks/{tid}/execution-requests"), json={"plan_version": v, "plan_digest": dg},
                       headers=hd("admin_a", "key-acc-a-execreq-1"))
    assert er.status_code == 201, er.text
    # execution + verification (the API advances the run to completion)
    st = x.client.post(x.url(f"/tasks/{tid}/executions"), headers=hd("admin_a", "key-acc-a-start-0001"))
    assert st.status_code == 202, st.text
    ex_id = st.json()["execution_id"]
    jj = jny(x, tid, "manager_a")
    assert jj["stage"] == "awaiting_review" and jj["execution"]["status"] == "succeeded"
    assert exec_ops(x, tid) == EXEC_EVENT_ORDER
    # result reviewed
    ch = x.client.get(x.url(f"/executions/{ex_id}/changes"), headers=x.h["manager_a"]).json()
    rv = x.client.post(x.url(f"/tasks/{tid}/result/accept"), json={"execution_id": ex_id, "diff_sha256": ch["diff_sha256"],
                       "comment": "reviewed and fine"}, headers=hd("manager_a"))
    assert rv.status_code == 200 and rv.json()["task"]["journey_state"] == "COMPLETED", rv.text

    # --- the task journey (task_events): ordered, contiguous seq, state path
    db = x.Session()
    evs = db.execute(select(TaskEvent).where(TaskEvent.task_id == tid).order_by(TaskEvent.seq)).scalars().all()
    assert [e.seq for e in evs] == list(range(1, len(evs) + 1))
    ops = [e.operation for e in evs]
    expected = ["created", "analysis_started", "context_collected", "plan_proposed", "plan_approved", "execution_requested",
                *EXEC_EVENT_ORDER, "result_accepted"]
    assert is_subsequence(expected, ops), ops
    states = [e.to_state for e in evs]
    assert is_subsequence(["CREATED", "ANALYZING", "AWAITING_APPROVAL", "APPROVED", "EXECUTING", "VERIFYING", "COMPLETED"], states), states
    assert db.get(Task, tid).journey_state == "COMPLETED"

    # --- outbox: contiguous aggregate_seq per aggregate; the task aggregate mirrors task_events; key event types present
    groups = outbox_groups(x.Session, a)
    assert_contiguous(groups)
    task_rows = groups[("task", str(tid))]
    lifecycle_rows = [r for r in task_rows if r.event_type.startswith("aurora.task.")]
    assert [r.event_type.split(".")[2] for r in lifecycle_rows] == ops
    assert any(r.event_type == "aurora.engineering.execution_requested.v1" for r in task_rows)
    types = {r.event_type for rows in groups.values() for r in rows}
    assert {"aurora.task.created.v1", "aurora.agent.execution.started.v1", "aurora.agent.execution.completed.v1",
            "aurora.approval.granted.v1", "aurora.engineering.execution_requested.v1", "aurora.engineering.execution.started.v1",
            "aurora.engineering.execution.completed.v1", "aurora.engineering.result.reviewed.v1"} <= types
    # relayed through the real relay: nothing lost, per-aggregate order kept in the stream
    redis = FakeStreamRedis()
    total = sum(len(rows) for rows in groups.values())
    assert relay_all(x.Session, redis) == total and len(redis.entries(STREAM)) == total
    per_agg = {}
    for _, f in redis.entries(STREAM):
        per_agg.setdefault((f["aggregate_type"], f["aggregate_id"]), []).append(int(f["aggregate_seq"]))
    assert all(seqs == list(range(1, len(seqs) + 1)) for seqs in per_agg.values())

    # --- audit: the expected actions, contiguous seq, verified chain
    rows = audit_rows(x.Session, a)
    assert [r.seq for r in rows] == list(range(1, len(rows) + 1))
    actions = [r.action for r in rows]
    for act in ("task.created", "engineering.analysis.started", "engineering.analysis.completed", "approval.granted",
                "engineering.execution.started", "engineering.execution.succeeded", "engineering.result.accepted"):
        assert act in actions, (act, actions)
    ver = x.client.get(f"/api/v1/organizations/{a}/audit-events/verify", headers=x.h["owner_a"])
    assert ver.status_code == 200 and ver.json()["valid"] is True and ver.json()["checked"] == len(rows)

    # --- one consistent correlation / trace id on the execution identity (analysis run and governed execution)
    exes = db.execute(select(KernelAgentExecution).where(KernelAgentExecution.task_id == tid)
                      .order_by(KernelAgentExecution.id)).scalars().all()
    assert len(exes) == 2
    assert {e.correlation_id for e in exes} == {cid} and {e.trace_id for e in exes} == {TRACE}
    assert {e.policy_version for e in exes} == {"iam.v1"}
    assert [e.workflow_instance_id for e in exes] == [svc.instance_id(tid, exes[0].id), exe.instance_id(tid, exes[1].id)]
    related = [o for rws in groups.values() for o in rws if o.aggregate_type in ("task", "agent_execution")]
    assert related and {o.correlation_id for o in related} == {cid}
    assert {r.correlation_id for r in rows if r.action.startswith(("engineering.", "task.", "approval."))
            and not r.action.startswith("engineering.repository.")} == {cid}      # (the repository was registered before the journey)


# ================================================================================================================ B
def test_b_worker_crash_resumes_without_reexecuting_and_retries_inflight_once(x, manual):
    """Scenario B. REAL: engine, durable history (PgWorkflowHistoryStore), leases, memoised activity results, a second engine
    instance. SIMULATED: process death (a BaseException raised inside the activity while its lease is held), lease expiry by an
    injected clock (no real waiting), Docker (FakeDocker)."""
    rid, tid, j = approved(x)
    a = x.ids["a"]
    ex_id = start(x, tid).json()["execution_id"]
    calls = {"n": 0}

    def probe(image):
        calls["n"] += 1
        if calls["n"] == 1:
            raise Crash("worker died inside exe.build_test")
        return True, ""
    exe.SANDBOX_HOOKS["probe"] = probe
    try:
        rt1 = svc.EngineeringRuntime(x.Session, lambda: x.kernel, worker_id="worker-1")
        with pytest.raises(Crash):
            exe.advance_execution(rt1, a, ex_id)
        names, started = hist_summary(history_of(x, tid, ex_id))
        assert started[-1][0] == "exe.build_test" and started[-1][1:] == (1, "worker-1")
        done_before = {n for n, _, _ in started[:-1]}
        assert "exe.generate" in done_before and x.prov.codegen_calls == 1
        # a second worker while the dead worker's lease is still live: it must NOT take over (no double run)
        rt2 = svc.EngineeringRuntime(x.Session, lambda: x.kernel, worker_id="worker-2")
        busy = exe.advance_execution(rt2, a, ex_id)
        assert busy.status == AdvanceStatus.BUSY and "worker-1" in busy.reason and calls["n"] == 1
        # the lease expires (clock jump): exactly one retry of the in-flight activity
        later = lambda: utc_now() + timedelta(hours=6)  # noqa: E731
        res = exe.advance_execution(rt2, a, ex_id, clock=later)
        assert res.status == AdvanceStatus.COMPLETED, res
    finally:
        exe.SANDBOX_HOOKS.pop("probe", None)
    assert calls["n"] >= 2                                              # crash + retry (+ the verifier's own probe)
    events = history_of(x, tid, ex_id)
    verify_history(svc.history_key(settings), exe.instance_id(tid, ex_id), events)      # hash chain intact
    names, started = hist_summary(events)
    per_activity = {}
    for n, attempt, worker in started:
        per_activity.setdefault(n, []).append((attempt, worker))
    assert per_activity["exe.build_test"] == [(1, "worker-1"), (2, "worker-2")]
    assert all(v == [(1, "worker-2")] for n, v in per_activity.items() if n not in ("exe.build_test",) and v[0][1] == "worker-2")
    assert all(len(v) == 1 for n, v in per_activity.items() if n != "exe.build_test")       # memoised ones never re-executed
    expired = [e for e in events if e.type == ACT_ATTEMPT_FAILED and e.data.get("error") == "lease_expired"]
    assert len(expired) == 1
    assert x.prov.codegen_calls == 1 and len(x.fd.runs()) == 4          # one model call, no repeated container
    assert exec_of(x, tid).status == "succeeded" and state(x, tid) == "VERIFYING"
    assert exec_ops(x, tid) == EXEC_EVENT_ORDER
    kinds = artifacts(x, ex_id)
    assert len(kinds) == len(set(kinds)) == 6
    assert len(x.Session().execute(select(VerificationRecord).where(
        VerificationRecord.verifier_kind == "engineering_result")).scalars().all()) == 1


# ================================================================================================================ C
def _publish(Session, redis, org, **kw):
    db = Session()
    row = make_event(db, org, **kw)
    db.close()
    assert relay_all(Session, redis) >= 1
    return row


def test_c_duplicate_event_is_processed_once(env):
    """Scenario C (duplicate delivery). REAL: producer (enqueue_outbox_event), relay, consumer, inbox, cursor, SQL.
    SIMULATED: Redis (FakeStreamRedis) - the same envelope is delivered twice, as at-least-once Redis would."""
    client, ids, h, Session = env
    redis, rec = FakeStreamRedis(), Recorder()
    row = _publish(Session, redis, ids["a"])
    c = new_consumer(Session, redis, rec)
    assert c.run_once() == {"processed": 1}
    (_, fields), = redis.entries(STREAM)
    redis.xadd(STREAM, fields)
    redis.xadd(STREAM, fields)
    assert c.run_once() == {"duplicate": 2}
    assert rec.calls == [row.id]                                        # side effect happened once
    (p,) = inbox_rows(Session)
    assert (p.consumer_name, p.event_id, p.organization_id) == ("acceptance-consumer", row.id, ids["a"])
    assert cursors(Session, "acceptance-consumer") == {(ids["a"], "task", "1"): 1}
    assert redis.pending(STREAM, "aurora-consumers") == []


def test_c_redelivery_after_crash_between_commit_and_xack_runs_handler_once(env):
    """Scenario C (crash between commit and XACK). REAL: consumer transaction (inbox + cursor + side effect commit together).
    SIMULATED: process death at the XACK (the ack call raises) and Redis (FakeStreamRedis keeps the message pending)."""
    client, ids, h, Session = env
    redis, rec = FakeStreamRedis(), Recorder()
    row = _publish(Session, redis, ids["a"])
    c = new_consumer(Session, redis, rec)
    real_ack = c._ack

    def dying_ack(msg_id):
        raise RuntimeError("worker died before XACK")
    c._ack = dying_ack
    with pytest.raises(RuntimeError):
        c.run_once()
    assert rec.calls == [row.id] and len(inbox_rows(Session)) == 1                       # committed
    assert cursors(Session, "acceptance-consumer") == {(ids["a"], "task", "1"): 1}
    assert len(redis.pending(STREAM, "aurora-consumers")) == 1                             # never acknowledged
    c2 = new_consumer(Session, redis, rec)                                                 # a new worker
    assert c2.run_once() == {"duplicate": 1}
    assert rec.calls == [row.id] and len(inbox_rows(Session)) == 1
    assert redis.pending(STREAM, "aurora-consumers") == []
    assert cursors(Session, "acceptance-consumer") == {(ids["a"], "task", "1"): 1}
    real_ack  # noqa: B018


# ================================================================================================================ D
def test_d_tenant_isolation_api_and_forged_envelope(x):
    """Scenario D. REAL: two organizations, the HTTP API with IAM, the consumer origin check. SIMULATED: Redis (FakeStreamRedis);
    the forged envelope is injected by hand as an attacker with stream write access would. RLS itself is in the postgres test."""
    a, b = x.ids["a"], x.ids["b"]
    rid, tid, j = approved(x)
    ex_id = start(x, tid).json()["execution_id"]
    base_b = f"/api/v1/organizations/{b}"
    base_a = f"/api/v1/organizations/{a}"
    # B's owner addressing B: A's resources do not exist
    for path in (f"/tasks/{tid}", f"/tasks/{tid}/events", f"/engineering/tasks/{tid}", f"/engineering/tasks/{tid}/journey",
                 f"/engineering/executions/{ex_id}", f"/engineering/executions/{ex_id}/changes",
                 f"/engineering/executions/{ex_id}/checks", f"/engineering/executions/{ex_id}/verification"):
        r = x.client.get(base_b + path, headers=x.h["owner_b"])
        assert r.status_code == 404, (path, r.status_code)
    assert x.client.get(base_b + "/tasks", headers=x.h["owner_b"]).json()["items"] == []
    assert x.client.get(base_b + "/engineering/tasks", headers=x.h["owner_b"]).json()["items"] == []
    aud_b = x.client.get(base_b + "/audit-events?limit=200", headers=x.h["owner_b"]).json()["items"]
    assert not [e for e in aud_b if e["action"].startswith(("engineering.", "task.", "approval."))]
    # B's owner addressing A's organization: not a member there (404 as the API defines it)
    for path in (f"/tasks/{tid}", f"/tasks/{tid}/events", f"/tasks", "/audit-events", "/audit-events/verify", "/approvals",
                 f"/engineering/executions/{ex_id}"):
        r = x.client.get(base_a + path, headers=x.h["owner_b"])
        assert r.status_code == 404, (path, r.status_code)
    for path, body in ((f"/tasks/{tid}/cancel", {"reason": "cross tenant"}), (f"/engineering/tasks/{tid}/reanalyze", {"reason": "cross tenant"})):
        r = x.client.post(base_b + path, json=body, headers={**x.h["owner_b"], "Idempotency-Key": "cross-tenant-key-9"})
        assert r.status_code == 404
    assert state(x, tid) == "VERIFYING"                                                    # nothing moved
    # forged cross-tenant envelope: A's real event relabelled as B's -> poison (origin_not_found), handler never runs
    db = x.Session()
    row = db.execute(select(OutboxEvent).where(OutboxEvent.organization_id == a, OutboxEvent.event_type == "aurora.task.created.v1")
                     ).scalars().first()
    genuine = build_envelope(row)
    forged = dict(genuine)
    forged["organization_id"] = str(b)
    payload = json.loads(genuine["payload"])
    payload["organization_id"] = b
    forged["payload"] = json.dumps(payload)
    redis, rec = FakeStreamRedis(), Recorder()
    redis.xadd(STREAM, forged)
    c = new_consumer(x.Session, redis, rec)
    assert c.run_once() == {"rejected": 1}
    assert rec.calls == [] and inbox_rows(x.Session) == []
    (_, poison), = redis.entries(POISON)
    assert poison["reason"] == "origin_not_found" and "payload" not in poison
    redis.xadd(STREAM, genuine)                                                            # the genuine one still works
    assert c.run_once() == {"processed": 1} and rec.calls == [row.id]


def test_d_rls_denies_cross_tenant_row_reads_postgres(x):
    """Scenario D on PostgreSQL: with the app-layer filter 'forgotten', FORCE ROW LEVEL SECURITY under a NOSUPERUSER NOBYPASSRLS role
    still hides tenant A's rows from a session scoped to tenant B (and refuses writing them). SIMULATED: Docker/AI as in A."""
    owner_engine = x.Session().get_bind()
    if owner_engine.dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL (TEST_DATABASE_URL)")
    a, b = x.ids["a"], x.ids["b"]
    rid, tid, j = approved(x)
    start(x, tid)
    role, url = _make_app_role(owner_engine)
    app_engine = create_engine(url)
    AppSession = sessionmaker(bind=app_engine, autoflush=False, expire_on_commit=False)
    tables = (("tasks", "company_id"), ("task_events", "organization_id"), ("kernel_agent_executions", "organization_id"),
              ("execution_artifacts", "organization_id"), ("verification_records", "organization_id"),
              ("enterprise_audit_events", "organization_id"), ("outbox_events", "organization_id"),
              ("workflow_history_events", "tenant_id"))
    owner = db = None
    try:
        owner = x.Session()
        for table, col in tables:
            n = owner.execute(text(f"SELECT count(*) FROM {table} WHERE {col} = :o"), {"o": str(a) if col == "tenant_id" else a}).scalar()
            assert n > 0, table
        db = AppSession()
        set_rls_org(db, b)
        for table, col in tables:
            assert db.execute(text(f"SELECT count(*) FROM {table} WHERE {col} = :o"),
                              {"o": str(a) if col == "tenant_id" else a}).scalar() == 0, table
            assert db.execute(text(f"SELECT count(*) FROM {table}")).scalar() == db.execute(
                text(f"SELECT count(*) FROM {table} WHERE {col} = :o"), {"o": str(b) if col == "tenant_id" else b}).scalar(), table
        db.rollback()
        set_rls_org(db, a)                                                                 # sanity: A sees its own rows
        assert db.execute(text("SELECT count(*) FROM task_events")).scalar() > 0
        db.rollback()
        set_rls_org(db, b)
        with pytest.raises(DBAPIError, match="row-level security"):
            db.execute(text("INSERT INTO processed_events (consumer_name, event_id, organization_id, event_type, processed_at) "
                            "VALUES ('c1', 'e-forged', :o, 'aurora.task.started.v1', now())"), {"o": a})
        db.rollback()
        db.close()
    finally:
        for s in (db, owner):  # an open transaction here holds locks that block DROP OWNED BY and the PG teardown TRUNCATE
            if s is not None:
                s.close()
        app_engine.dispose()
        with owner_engine.begin() as c:
            c.execute(text(f"DROP OWNED BY {role}"))
            c.execute(text(f"DROP ROLE {role}"))


# ================================================================================================================ E
@pytest.fixture
def health_reset():
    reg = gw_svc.get_health_registry()
    for pid in ("openai", "local", "other"):
        reg.reset(pid)
    yield
    for pid in ("openai", "local", "other"):
        reg.reset(pid)


def drive_to_terminal(eng, tid, rounds=8):
    """The worker resumes a retry-pending analysis after its back-off: jump the clock until the run is terminal."""
    from app import engineering_worker
    rt = svc.EngineeringRuntime(eng.Session, lambda: eng.kernel)
    for k in range(1, rounds + 1):
        if journey(eng, tid)["task"]["journey_state"] in ("FAILED", "AWAITING_APPROVAL"):
            break
        engineering_worker.advance_pending(eng.Session, runtime=rt, clock=lambda k=k: utc_now() + timedelta(hours=3 * k))
    return journey(eng, tid)


def test_e_primary_provider_unavailable_retries_then_falls_back_within_bounds(eng, monkeypatch, health_reset):
    """Scenario E (fallback). REAL: AI gateway (retry bounds, fallback routing, health, budgets, usage evidence), workflow engine, API.
    SIMULATED: both AI providers are stub adapters (the primary always raises UNAVAILABLE); no network, no real model."""
    eng.fake.fail = ProviderError(ErrorCategory.UNAVAILABLE, "primary down")
    second = type(eng.fake)()
    second.desc = dataclasses.replace(second.desc, provider_id="local", pricing=Pricing("USD", 5.0, 10.0))
    second.provider_id = "local"
    second.interp, second.plan = eng.fake.interp, eng.fake.plan
    monkeypatch.setattr(gw_svc, "build_providers", lambda config=settings: {"openai": eng.fake, "local": second})
    store = InMemorySecretStore({"ai/providers/openai/api_key": KEY, "ai/providers/local/api_key": KEY},
                                {"service:ai-gateway": ("ai/providers/",)})
    monkeypatch.setattr(gw_svc, "build_secret_store", lambda config=settings: store)
    from datetime import datetime, timezone
    db = eng.Session()
    db.add(AIModelApproval(organization_id=eng.ids["a"], provider_id="local", model_id="fake-model", status="approved",
                           decided_at=datetime.now(timezone.utc), note="test"))
    db.commit()
    allow_engineering(eng, allowed_providers=["openai", "local"])
    rid = register(eng)
    tid = submit(eng, rid).json()["task_id"]
    j = journey(eng, tid)
    assert j["task"]["journey_state"] == "AWAITING_APPROVAL" and j["run"]["status"] == "succeeded", j["run"]
    assert 3 <= len(eng.fake.calls) <= 6                       # (MAX_RETRIES + 1) per gateway request, 2 requests, never unbounded
    assert len(second.calls) == 2                              # interpretation + plan served by the fallback
    rows = usage_rows(eng.Session, eng.ids["a"])
    assert [r.provider for r in rows] == ["local", "local"] and all(r.outcome == "success" for r in rows)
    assert all(1 <= r.attempts <= 4 for r in rows)


def test_e_all_providers_fail_closes_with_recorded_error_and_bounded_retries(eng, health_reset):
    """Scenario E (fail closed). REAL: gateway retry bound, usage/audit evidence, task failure path. SIMULATED: the only provider is a
    stub that always raises UNAVAILABLE."""
    eng.fake.fail = ProviderError(ErrorCategory.UNAVAILABLE, "down")
    allow_engineering(eng)
    rid = register(eng)
    tid = submit(eng, rid).json()["task_id"]
    assert journey(eng, tid)["task"]["journey_state"] == "ANALYZING"       # retryable: the workflow waits for its back-off
    j = drive_to_terminal(eng, tid)
    assert j["task"]["journey_state"] == "FAILED" and j["plan"] is None
    assert j["run"]["status"] in ("failed", "blocked")
    # the circuit breaker opens after the first failed requests, so later workflow attempts are denied without a provider call
    assert j["run"]["error_code"] in ("provider_error", "no_authorized_provider")
    assert 3 <= len(eng.fake.calls) <= 9                       # (MAX_RETRIES + 1) gateway attempts per request, never more
    rows = usage_rows(eng.Session, eng.ids["a"])
    first = [r for r in rows if r.error_category == "provider_error"]
    assert first and first[0].outcome == "failed" and first[0].attempts == 3
    assert all(r.outcome in ("failed", "denied") for r in rows) and len(rows) <= 3


def test_e_provider_timeout_fails_closed_without_unbounded_retry(eng, health_reset):
    """Scenario E (timeout). REAL: gateway timeout classification and retry policy. SIMULATED: stub provider raising TIMEOUT."""
    eng.fake.fail = ProviderError(ErrorCategory.TIMEOUT, "timed out")
    allow_engineering(eng)
    rid = register(eng)
    tid = submit(eng, rid).json()["task_id"]
    j = drive_to_terminal(eng, tid)
    assert j["task"]["journey_state"] == "FAILED" and j["run"]["error_code"] in ("provider_error", "no_authorized_provider") and j["plan"] is None
    assert 1 <= len(eng.fake.calls) <= 9
    rows = usage_rows(eng.Session, eng.ids["a"])
    assert rows and len(rows) <= 3 and all(r.outcome in ("failed", "denied") for r in rows)
    assert rows[0].error_category == "provider_error"                          # the first cause is recorded


def test_e_restricted_data_never_reaches_an_external_provider_after_primary_failure(eng, monkeypatch, health_reset):
    """Scenario E (egress). REAL: gateway egress policy / classification / local-only purposes. SIMULATED: a local stub (fails) and an
    EXTERNAL stub (must never be called) - the request carries a secret-like string and the tenant policy even enables external AI."""
    eng.fake.fail = ProviderError(ErrorCategory.UNAVAILABLE, "down")
    ext = type(eng.fake)()
    ext.desc = dataclasses.replace(ext.desc, location="external")
    ext.interp, ext.plan = eng.fake.interp, eng.fake.plan
    monkeypatch.setattr(gw_svc, "build_providers", lambda config=settings: {"openai": eng.fake, "other": ext})
    allow_engineering(eng, allowed_providers=["openai", "other"], external_enabled=True, max_external_classification="CONFIDENTIAL")
    rid = register(eng, classification="restricted")
    tid = submit(eng, rid, text=f"Please add a greeting. aws key {SECRET_TEXT} and jane.doe@example.com").json()["task_id"]
    j = drive_to_terminal(eng, tid)
    assert j["task"]["journey_state"] == "FAILED" and j["run"]["error_code"]
    assert ext.calls == []                                     # nothing left the platform
    rows = usage_rows(eng.Session, eng.ids["a"])
    assert rows and all(r.provider != "other" for r in rows)
    blob = repr([{c.name: getattr(r, c.name) for c in r.__table__.columns} for r in rows]) + json.dumps(j)
    blob += "".join(e.details for e in audit_rows(eng.Session, eng.ids["a"]))
    assert SECRET_TEXT not in blob


# ================================================================================================================ F
def _put_kill(x, active, reason="acceptance emergency stop"):
    r = x.client.put(f"/api/v1/organizations/{x.ids['a']}/agent-kill-switch", json={"active": active, "reason": reason},
                     headers=x.h["admin_a"])
    assert r.status_code == 200, r.text
    return r.json()


def _global_kill(x, on):
    gw = x.kernel.tool_gateway(x.ids["a"])
    (gw.kill_global if on else gw.resume_global)(str(mint_service_principal("operator")), "acceptance break-glass")
    return gw


def _switch(x, scope, on):
    if scope == "tenant":
        return _put_kill(x, on)
    return _global_kill(x, on)


def _kill_audit(x):
    rows = [r for r in audit_rows(x.Session, x.ids["a"]) if r.action == "agent.kill_switch.changed"]
    ob = [o for o in x.Session().execute(select(OutboxEvent).where(
        OutboxEvent.organization_id == x.ids["a"], OutboxEvent.event_type == "aurora.agent.kill_switch.changed.v1")).scalars()]
    return [json.loads(r.details)["state"] for r in rows], [json.loads(o.payload)["state"] for o in ob]


def _approved_task(x, rid, n):
    tid = submit_task(x, rid)
    j = p3(x, tid)
    approve_plan(x, tid, j)
    exec_request(x, tid, j, key=f"exec-req-key-f-{n:04d}")
    return tid


@pytest.mark.parametrize("scope", ["tenant", "global"])
def test_f_emergency_stop_halts_workflow_before_next_step_and_resumes_after_deactivation(x, manual, scope):
    """Scenario F (engine). REAL: kill switch (tenant via the audited admin API; global via the break-glass gateway call), engine
    pre-step check, start admission, audit + outbox. SIMULATED: Docker (FakeDocker); the stop is thrown from inside the code
    generation step by the stub model, to prove the NEXT step never starts."""
    rid, tid, j = approved(x)
    tid3 = _approved_task(x, rid, 3)
    ex_id = start(x, tid).json()["execution_id"]
    x.prov.on_codegen = lambda: _switch(x, scope, True)
    run_by_hand(x, ex_id)
    x.prov.on_codegen = None
    ex = exec_of(x, tid)
    assert ex.status == "blocked" and ex.error == "kill_switch_active" and state(x, tid) == "FAILED"
    assert x.fd.runs() == []                                                  # no container: the next step never started
    ops = ops_of(x, tid)
    assert "execution_failed" in ops and "patch_validated" not in ops and "build_completed" not in ops and "result_ready" not in ops
    events = history_of(x, tid, ex_id)
    assert events[-1].type == WF_HALTED and events[-1].data["reason"] == "kill_switch"
    names, started = hist_summary(events)
    assert [n for n, _, _ in started][-1] == "exe.generate"                   # nothing was started after the stop
    # a new run is refused while stopped
    stopped_task = submit_task(x, rid)                                        # a new analysis is refused too (fails closed)
    assert state(x, stopped_task) == "FAILED" and p3(x, stopped_task)["run"]["error_code"] == "kill_switch_active"
    r = start(x, tid3)                                                        # an approved task cannot start while stopped
    assert r.status_code == 503 and r.json()["code"] == "kill_switch_active" and exec_of(x, tid3) is None
    # event + audit of the switch
    if scope == "tenant":
        assert _kill_audit(x) == (["on"], ["on"])
    else:
        gw_events = [e for e in x.kernel.tool_gateway(x.ids["a"]).sink.events if getattr(e, "detail", {}).get("state") == "global_on"]
        assert len(gw_events) == 1
    # deactivation allows resumption: a fresh task runs to review
    _switch(x, scope, False)
    if scope == "tenant":
        assert _kill_audit(x) == (["on", "off"], ["on", "off"])
    ex3 = start(x, tid3)
    assert ex3.status_code == 202
    run_by_hand(x, ex3.json()["execution_id"])
    assert jny(x, tid3)["stage"] == "awaiting_review" and exec_of(x, tid3).status == "succeeded"


def test_f_software_worker_claims_nothing_while_stopped_and_resumes_after(x, monkeypatch, tmp_path):
    """Scenario F (software worker). REAL: software_worker claim loop, the real AgentKernel kill switch (tenant, then global),
    RLS system scope, SQL. SIMULATED: the model-assisted generator and the Docker test runner are stubbed (docker calls are counted)."""
    a, b = x.ids["a"], x.ids["b"]
    db = x.Session()
    uid = db.execute(select(User.id).where(User.email == "owner_a@t.local")).scalar()
    runs = {}
    from datetime import datetime, timezone
    t0 = datetime.now(timezone.utc) - timedelta(minutes=1)
    for i, org in enumerate((a, b)):
        p = SoftwareProject(company_id=org, name=f"P{org}", created_by=uid)
        db.add(p)
        db.flush()
        t = SoftwareTask(company_id=org, project_id=p.id, title=f"T{org}", created_by=uid)
        db.add(t)
        db.flush()
        r = SoftwareTaskRun(company_id=org, project_id=p.id, task_id=t.id, request_id=f"req-acc-{org}", requested_by=uid,
                            status="approved_waiting_for_worker", created_at=t0 + timedelta(seconds=i), updated_at=t0 + timedelta(seconds=i))
        db.add(r)
        db.flush()
        runs[org] = r.id
    db.commit()
    docker = []
    monkeypatch.setattr(sw_worker, "SessionLocal", x.Session)
    monkeypatch.setattr(sw_worker, "generate_source_ex",
                        lambda p, t: ("def f():\n    return 1\n", "def test_f():\n    assert True\n", "deterministic", None))
    monkeypatch.setattr(sw_worker, "run_tests", lambda target, **kw: docker.append(target) or
                        {"status": "passed", "tests_executed": True, "passed": 1, "failed": 0})
    monkeypatch.setattr(ak, "get_agent_kernel", lambda: x.kernel)

    def status(org):
        s = x.Session()
        return s.get(SoftwareTaskRun, runs[org]).status
    root = tmp_path / "swout"
    _put_kill(x, True)                                                    # tenant A stopped: A is never claimed, B is not starved
    assert sw_worker.process_one(root) is True
    assert status(a) == "approved_waiting_for_worker" and status(b) == "completed" and len(docker) == 1
    # global stop: nothing is claimed and no test container is started
    _put_kill(x, False)
    _global_kill(x, True)
    assert sw_worker.process_one(root) is False
    assert status(a) == "approved_waiting_for_worker" and len(docker) == 1
    # a stop that lands after the claim blocks the Docker test step ("blocked" report, tests not run)
    _global_kill(x, False)
    calls = {"n": 0}
    real_scope = x.kernel.kill_switch_scope

    def scope_after_claim(db_, org):
        calls["n"] += 1
        return None if calls["n"] == 1 else "tenant"
    monkeypatch.setattr(x.kernel, "kill_switch_scope", scope_after_claim)
    assert sw_worker.process_one(root) is True
    assert len(docker) == 1                                              # blocked: the runner never started a container
    s = x.Session()
    assert "kill_switch_active" in s.get(SoftwareTaskRun, runs[a]).result_json
    monkeypatch.setattr(x.kernel, "kill_switch_scope", real_scope)
    assert _kill_audit(x) == (["on", "off"], ["on", "off"])               # the tenant switch change was audited and emitted
    # resumption: with the switches off a new queued run is processed and its tests run
    s = x.Session()
    r = SoftwareTaskRun(company_id=b, project_id=s.get(SoftwareTaskRun, runs[b]).project_id, task_id=s.get(SoftwareTaskRun, runs[b]).task_id,
                        request_id="req-acc-resume", requested_by=uid, status="approved_waiting_for_worker")
    s.add(r)
    s.commit()
    assert sw_worker.process_one(root) is True and len(docker) == 2


# ================================================================================================================ G
@pytest.mark.parametrize("failure", ["verifier_reruns_tests_fail", "producer_tests_fail"])
def test_g_verification_failure_never_accepts_and_has_no_merge_or_deploy_path(x, failure):
    """Scenario G. REAL: execution workflow, independent verifier, result gate, audit/outbox/task events, API route table.
    SIMULATED: the sandbox (FakeDocker) returns failing unit tests - from the verifier's own re-run, or from the producer's run."""
    if failure == "verifier_reruns_tests_fail":
        x.fd.verify_test_rc = 1
    else:
        x.fd.test_rc = 1
    before = repo_fingerprint(x.gitrepo)
    rid, tid, j = approved(x)
    assert start(x, tid).status_code == 202
    ex = exec_of(x, tid)
    code = "verification_failed" if failure == "verifier_reruns_tests_fail" else "tests_failed"
    assert ex.status == "failed" and ex.error == code, (ex.status, ex.error)
    assert state(x, tid) == "FAILED"                                           # never VERIFYING / COMPLETED
    db = x.Session()
    assert db.get(Task, tid).status != "completed"
    jj = jny(x, tid)
    assert jj["stage"] == "failed" and jj["execution"]["error"] == code
    assert "accept_result" not in jj["available_actions"]
    r = x.client.post(x.url(f"/tasks/{tid}/result/accept"), json={"execution_id": ex.id, "diff_sha256": "0" * 64, "comment": "force it"},
                      headers=x.h["manager_a"])
    assert r.status_code == 409
    assert "result_ready" not in ops_of(x, tid) and "result_accepted" not in ops_of(x, tid) and "execution_failed" in ops_of(x, tid)
    assert "engineering.exec.result" not in artifacts(x, ex.id)
    if failure == "verifier_reruns_tests_fail":
        vr = db.execute(select(VerificationRecord).where(VerificationRecord.verifier_kind == "engineering_result")).scalar_one()
        assert vr.verdict == "fail"
    else:
        ck = x.client.get(x.url(f"/executions/{ex.id}/checks"), headers=x.h["owner_a"]).json()
        assert ck["tests"]["status"] == "failed" and ck["gate"]["allowed"] is False
    # events / audit / outbox reflect the failure
    actions = [r_.action for r_ in audit_rows(x.Session, x.ids["a"])]
    assert "engineering.execution.failed" in actions and "engineering.result.accepted" not in actions
    types = {o.event_type for rows in outbox_groups(x.Session, x.ids["a"]).values() for o in rows}
    assert "aurora.engineering.execution.completed.v1" in types and "aurora.engineering.result.reviewed.v1" not in types
    done = [json.loads(o.payload) for o in db.execute(select(OutboxEvent).where(
        OutboxEvent.event_type == "aurora.engineering.execution.completed.v1")).scalars()]
    assert done and done[-1]["status"] == "failed" and done[-1]["code"] == code
    # no auto-merge / deploy path: repository untouched, sandbox only ran build/test, no such route exists
    assert repo_fingerprint(x.gitrepo) == before
    assert {c[1] for c in x.fd.cmds} <= {"image", "run", "ps", "rm", "inspect"}
    paths = [r_.path for r_ in fastapi_app.routes if hasattr(r_, "path") and ("/engineering" in r_.path or "/executions" in r_.path)]
    assert paths and not [p for p in paths if any(w in p.lower() for w in ("merge", "deploy", "push", "release", "promote"))]


# ================================================================================================================ H
def test_h_process_restart_workflow_resumes_from_durable_history_with_verified_chain(x, manual):
    """Scenario H (workflow). REAL: durable history in SQL, hash chain, memoised results, a brand-new engine / runtime / session
    factory / kernel. SIMULATED: the process death (BaseException inside an activity) and the restart itself (all in-memory objects are
    dropped and re-created over the same database); Docker (FakeDocker)."""
    rid, tid, j = approved(x)
    a = x.ids["a"]
    ex_id = start(x, tid).json()["execution_id"]
    iid = exe.instance_id(tid, ex_id)
    calls = {"n": 0}

    def probe(image):
        calls["n"] += 1
        if calls["n"] == 1:
            raise Crash("process died")
        return True, ""
    exe.SANDBOX_HOOKS["probe"] = probe
    try:
        with pytest.raises(Crash):
            exe.advance_execution(svc.EngineeringRuntime(x.Session, lambda: x.kernel, worker_id="old-process"), a, ex_id)
        bind = x.Session().get_bind()
        before_codegen = x.prov.codegen_calls
        # ---- restart: new session factory, new kernel, new runtime, new engine; nothing of the old process is reused
        Session2 = sessionmaker(bind=bind, autoflush=False, expire_on_commit=False)
        kernel2 = AgentKernel(x.manifests, [])
        rt2 = svc.EngineeringRuntime(Session2, lambda: kernel2, worker_id="new-process")
        engine2 = exe.build_engine(rt2, a)
        persisted = engine2.store.read(iid)
        verify_history(svc.history_key(settings), iid, persisted)                    # chain verified from durable state
        assert engine2.state(iid).pending.name == "exe.build_test" and not engine2.state(iid).terminal
        res = exe.advance_execution(rt2, a, ex_id, clock=lambda: utc_now() + timedelta(hours=6))
        assert res.status == AdvanceStatus.COMPLETED
    finally:
        exe.SANDBOX_HOOKS.pop("probe", None)
    assert x.prov.codegen_calls == before_codegen == 1                                  # memoised: not re-executed after restart
    final = exe.build_engine(rt2, a).store.read(iid)
    verify_history(svc.history_key(settings), iid, final)
    assert final[:len(persisted)] == persisted                                       # append-only: the old history is a prefix
    assert exec_of(x, tid).status == "succeeded" and exec_ops(x, tid) == EXEC_EVENT_ORDER


def test_h_process_restart_relay_and_consumer_resume_without_loss_or_duplication(env):
    """Scenario H (eventing). REAL: outbox (aggregate_seq, published_at), relay, consumer inbox + cursors, SQL; everything in memory
    (sessions, consumer, relay call) is re-created for the restart. SIMULATED: Redis (one FakeStreamRedis that survives, as a real
    Redis would survive an application restart) and the process death (the consumer dies before its XACK)."""
    client, ids, h, Session = env
    a = ids["a"]
    ops = ("started", "completed", "approved")
    expected = []
    for op in ops:
        for agg in (1, 2):                                                               # interleaved aggregates
            db = Session()
            expected.append(make_event(db, a, aggregate_id=agg, op=op).id)
            db.close()
    assert_contiguous(outbox_groups(Session, a))
    redis, rec = FakeStreamRedis(), Recorder()
    db = Session()
    assert relay_outbox_events_once(db, redis, limit=4) == 4                              # partial publish, then the process dies
    db.close()
    c1 = new_consumer(Session, redis, rec)
    real_ack, acks = c1._ack, {"n": 0}

    def dying_ack(msg_id):
        acks["n"] += 1
        if acks["n"] == 2:
            raise RuntimeError("process died before XACK")
        real_ack(msg_id)
    c1._ack = dying_ack
    with pytest.raises(RuntimeError):
        c1.run_once(count=3)
    # ---- restart: new session factory, new relay pass, new consumer; the stream (Redis) and the database persist
    Session2 = sessionmaker(bind=Session.kw["bind"], autoflush=False, expire_on_commit=False)
    assert relay_all(Session2, redis) == 2                                                # only the unpublished remainder
    c2 = new_consumer(Session2, redis, rec)
    drain(c2)
    assert len(redis.entries(STREAM)) == 6 and not redis.entries(POISON)                  # no loss, no duplicate publication
    assert sorted(rec.calls) == sorted(expected) and len(rec.calls) == 6                  # every handler effect exactly once
    assert sorted(p.event_id for p in inbox_rows(Session2)) == sorted(expected)
    assert cursors(Session2, "acceptance-consumer") == {(a, "task", "1"): 3, (a, "task", "2"): 3}
    assert redis.pending(STREAM, "aurora-consumers") == []
    db = Session2()
    assert all(r.published_at is not None for r in db.execute(select(OutboxEvent)).scalars())
    assert relay_all(Session2, redis) == 0 and len(redis.entries(STREAM)) == 6
