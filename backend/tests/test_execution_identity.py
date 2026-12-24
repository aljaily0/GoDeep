"""Execution identity + correlation/trace propagation (migration 0049): traceability only, no OpenTelemetry."""
import asyncio
import importlib.util
import json
import logging
import pathlib
from datetime import timedelta

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

from app import engineering_execution_service as exe
from app import engineering_service as es
from app import engineering_worker
from app.enterprise_core import CURRENT_POLICY_VERSION
from app.models import Base, EnterpriseAuditEvent, KernelAgentExecution, OutboxEvent
from app.observability import JsonLogFormatter, configure_worker_logging
from app.problem import (CorrelationIdMiddleware, correlation_scope, get_correlation_id, get_trace_id, parse_traceparent)
from tests.engineering_helpers import sw, env, eng, allow_engineering, register  # noqa: F401
from tests.test_engineering_execution_flow import (  # noqa: F401
    x, manual, approved, start, exec_of, rt_for)

TRACE = "0af7651916cd43dd8448eb211c80319c"
GOOD_TP = f"00-{TRACE}-b7ad6b7169203331-01"
MIG = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0049_execution_identity.py"


def _migration():
    spec = importlib.util.spec_from_file_location("mig0049", MIG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ------------------------------------------------------------------------------------------- model + migration
def test_model_has_identity_columns_and_round_trips():
    eng_ = sa.create_engine("sqlite://")
    Base.metadata.create_all(eng_)
    cols = {c["name"] for c in sa.inspect(eng_).get_columns("kernel_agent_executions")}
    assert {"workflow_instance_id", "policy_version", "correlation_id"} <= cols
    assert "ix_kernel_agent_executions_workflow_instance_id" in {
        i["name"] for i in sa.inspect(eng_).get_indexes("kernel_agent_executions")}
    from sqlalchemy.orm import Session
    with Session(eng_) as s:
        s.add(KernelAgentExecution(organization_id=1, task_id=2, agent_id="a", status="running", requested_by_kind="user",
                                   requested_by_id="1", workflow_instance_id="eng:2:1", policy_version="iam.v1",
                                   correlation_id="cid-12345678"))
        s.commit()
        row = s.execute(select(KernelAgentExecution)).scalar_one()
        assert (row.workflow_instance_id, row.policy_version, row.correlation_id) == ("eng:2:1", "iam.v1", "cid-12345678")


def _old_table(conn):
    conn.execute(sa.text(
        "CREATE TABLE kernel_agent_executions (id INTEGER PRIMARY KEY, organization_id INTEGER NOT NULL, task_id INTEGER, "
        "agent_id VARCHAR(100) NOT NULL, status VARCHAR(20) NOT NULL)"))
    rows = [(1, 1, 5, "engineering-intelligence"), (2, 1, 5, "engineering-executor"), (3, 1, None, "engineering-intelligence"),
            (4, 1, 6, "some-inline-agent")]
    for r in rows:
        conn.execute(sa.text("INSERT INTO kernel_agent_executions VALUES (:i, :o, :t, :a, 'succeeded')"),
                     dict(i=r[0], o=r[1], t=r[2], a=r[3]))


def test_migration_upgrade_backfills_only_derivable_rows_and_downgrade_is_reversible():
    mig = _migration()
    e = sa.create_engine("sqlite://")
    with e.begin() as conn:
        _old_table(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mig.upgrade()
            cols = {c["name"] for c in sa.inspect(conn).get_columns("kernel_agent_executions")}
            assert {"workflow_instance_id", "policy_version", "correlation_id"} <= cols
            assert mig.INDEX in {i["name"] for i in sa.inspect(conn).get_indexes("kernel_agent_executions")}
            got = dict(conn.execute(sa.text("SELECT id, workflow_instance_id FROM kernel_agent_executions")).all())
            assert got == {1: "eng:5:1", 2: "exe:5:2", 3: None, 4: None}     # null task / inline agent: never guessed
            assert conn.execute(sa.text("SELECT count(*) FROM kernel_agent_executions WHERE policy_version IS NOT NULL "
                                        "OR correlation_id IS NOT NULL")).scalar() == 0
            mig.upgrade()                                                   # idempotent
            mig.downgrade()
            cols = {c["name"] for c in sa.inspect(conn).get_columns("kernel_agent_executions")}
            assert not ({"workflow_instance_id", "policy_version", "correlation_id"} & cols)
            assert conn.execute(sa.text("SELECT count(*) FROM kernel_agent_executions")).scalar() == 4


def test_backfill_formats_match_the_services_instance_id():
    assert es.instance_id(5, 1) == "eng:5:1" and exe.instance_id(5, 2) == "exe:5:2"
    mig = _migration()
    assert mig.PREFIX_BY_AGENT == {"engineering-intelligence": "eng", "engineering-executor": "exe"}


# ----------------------------------------------------------------------------------------------- traceparent
def _call_middleware(headers):
    seen = {}

    async def app(scope, receive, send):
        seen["trace"], seen["cid"] = get_trace_id(), get_correlation_id()
        await send({"type": "http.response.start", "status": 200, "headers": []})

    sent = []

    async def send(m):
        sent.append(m)

    scope = {"type": "http", "headers": [(k.encode(), v.encode()) for k, v in headers]}
    asyncio.run(CorrelationIdMiddleware(app)(scope, None, send))
    hdrs = dict(sent[0]["headers"])
    return seen, hdrs


def test_valid_traceparent_is_exposed_and_reset_after_the_request():
    seen, hdrs = _call_middleware([("traceparent", GOOD_TP), ("x-correlation-id", "corr-abcdefgh")])
    assert seen == {"trace": TRACE, "cid": "corr-abcdefgh"}
    assert b"traceparent" not in hdrs and hdrs[b"x-correlation-id"] == b"corr-abcdefgh"
    assert get_trace_id() == "" and get_correlation_id() == ""


def test_malformed_traceparent_is_ignored():
    bad = [f"01-{TRACE}-b7ad6b7169203331-01", f"00-{'0' * 32}-b7ad6b7169203331-01", f"00-{TRACE}-{'0' * 16}-01",
           f"00-{TRACE.upper()}-b7ad6b7169203331-01", f"00-{TRACE[:-1]}-b7ad6b7169203331-01", f"00-{TRACE}-b7ad6b7169203331-1",
           "garbage", "", f"00-{TRACE}-b7ad6b7169203331-01-extra"]
    for v in bad:
        assert parse_traceparent(v) == "", v
        seen, _ = _call_middleware([("traceparent", v)])
        assert seen["trace"] == "", v
    assert _call_middleware([])[0]["trace"] == ""


# ------------------------------------------------------------------------------------------------ scope + logs
def test_correlation_scope_restores_and_never_leaks():
    assert get_correlation_id() == ""
    with correlation_scope("outer-corr-0001"):
        with correlation_scope(None) as inner:
            assert inner.startswith("wrk-") and get_correlation_id() == inner
        with correlation_scope("bad id!"):                              # invalid value: fresh id, never trusted
            assert get_correlation_id().startswith("wrk-")
        assert get_correlation_id() == "outer-corr-0001"
    try:
        with correlation_scope("x-corr-12345"):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert get_correlation_id() == ""


def test_worker_logging_helper_emits_json_with_correlation_id():
    root = logging.getLogger()
    saved, level = list(root.handlers), root.level
    try:
        configure_worker_logging()
        assert len(root.handlers) == 1 and isinstance(root.handlers[0].formatter, JsonLogFormatter)
        rec = logging.LogRecord("w", logging.INFO, __file__, 1, "hello %s", ("x",), None)
        with correlation_scope("log-corr-00001"):
            out = json.loads(root.handlers[0].formatter.format(rec))
        assert out["message"] == "hello x" and out["correlation_id"] == "log-corr-00001"
        assert "correlation_id" not in json.loads(root.handlers[0].formatter.format(rec))
    finally:
        root.handlers[:] = saved
        root.setLevel(level)


# -------------------------------------------------------------------------------- API-created engineering rows
def _post_request(g, rid, cid, traceparent=None):
    h = {**g.h["admin_a"], "Idempotency-Key": f"key-ident-{cid}", "X-Correlation-ID": cid}
    if traceparent:
        h["traceparent"] = traceparent
    r = g.client.post(g.url("/requests"), json={"repository_id": rid, "title": "Add greeting", "request": "Please add a greeting function."},
                      headers=h)
    assert r.status_code == 202, r.text
    assert r.headers["x-correlation-id"] == cid
    return r.json()["task_id"]


def test_analysis_row_records_identity_and_traceparent_trace_id(eng):
    allow_engineering(eng)
    rid = register(eng)
    tid = _post_request(eng, rid, "corr-analysis-001", GOOD_TP)
    row = eng.Session().execute(select(KernelAgentExecution).where(KernelAgentExecution.task_id == tid)).scalar_one()
    assert row.correlation_id == "corr-analysis-001" and row.policy_version == CURRENT_POLICY_VERSION == "iam.v1"
    assert row.workflow_instance_id == es.instance_id(tid, row.id)
    assert row.trace_id == TRACE


def test_analysis_without_traceparent_keeps_a_random_trace_id(eng):
    allow_engineering(eng)
    rid = register(eng)
    tid = _post_request(eng, rid, "corr-analysis-002", "00-" + "0" * 32 + "-b7ad6b7169203331-01")   # all-zero: ignored
    row = eng.Session().execute(select(KernelAgentExecution).where(KernelAgentExecution.task_id == tid)).scalar_one()
    assert row.trace_id != "0" * 32 and len(row.trace_id) == 32 and row.correlation_id == "corr-analysis-002"


def _max_seq(g):
    """audit seq is per organization: measure and compare inside organization A only."""
    return max(e.seq for e in g.Session().execute(
        select(EnterpriseAuditEvent).where(EnterpriseAuditEvent.organization_id == g.ids["a"])).scalars())


def _audit_after(g, seq):
    return g.Session().execute(select(EnterpriseAuditEvent).where(
        EnterpriseAuditEvent.organization_id == g.ids["a"], EnterpriseAuditEvent.seq > seq)).scalars().all()


def test_worker_binds_the_execution_correlation_id_and_does_not_leak(eng):
    allow_engineering(eng)
    rid = register(eng)
    real = es.advance_execution
    es.advance_execution = lambda *a, **k: None             # the API's best-effort advance "never happened"
    try:
        tid = _post_request(eng, rid, "corr-worker-0001")
    finally:
        es.advance_execution = real
    db = eng.Session()
    before_seq = _max_seq(eng)
    before_outbox = {o.id for o in db.execute(select(OutboxEvent)).scalars()}
    later = lambda: __import__("datetime").datetime.now(__import__("datetime").timezone.utc) + timedelta(minutes=30)  # noqa: E731
    rt = es.EngineeringRuntime(eng.Session, lambda: eng.kernel)
    assert engineering_worker.advance_pending(eng.Session, runtime=rt, clock=later) == 1
    assert get_correlation_id() == ""                         # reset after the run
    db2 = eng.Session()
    new_audit = _audit_after(eng, before_seq)
    new_outbox = [o for o in db2.execute(select(OutboxEvent).where(OutboxEvent.organization_id == eng.ids["a"])).scalars()
                  if o.id not in before_outbox]
    assert new_audit and new_outbox
    assert {e.correlation_id for e in new_audit} == {"corr-worker-0001"}
    assert {o.correlation_id for o in new_outbox} == {"corr-worker-0001"}


def test_worker_uses_a_fresh_wrk_id_when_the_row_has_no_correlation_id(eng):
    allow_engineering(eng)
    rid = register(eng)
    real = es.advance_execution
    es.advance_execution = lambda *a, **k: None
    try:
        tid = _post_request(eng, rid, "corr-worker-0002")
    finally:
        es.advance_execution = real
    db = eng.Session()
    row = db.execute(select(KernelAgentExecution)).scalar_one()
    row.correlation_id = None                                 # a row that predates migration 0049
    db.commit()
    before_seq = _max_seq(eng)
    later = lambda: __import__("datetime").datetime.now(__import__("datetime").timezone.utc) + timedelta(minutes=30)  # noqa: E731
    rt = es.EngineeringRuntime(eng.Session, lambda: eng.kernel)
    engineering_worker.advance_pending(eng.Session, runtime=rt, clock=later)
    new = _audit_after(eng, before_seq)
    assert new and all((e.correlation_id or "").startswith("wrk-") for e in new)
    assert get_correlation_id() == ""


# -------------------------------------------------------------------------------- API-created governed execution
def test_execution_row_records_identity_and_worker_advances_under_its_correlation(x, manual):
    rid, tid, j = approved(x)
    h = {**x.h["admin_a"], "Idempotency-Key": "start-ident-0001", "X-Correlation-ID": "corr-exec-00001", "traceparent": GOOD_TP}
    r = x.client.post(x.url(f"/tasks/{tid}/executions"), headers=h)
    assert r.status_code == 202, r.text
    ex = exec_of(x, tid)
    assert ex.correlation_id == "corr-exec-00001" and ex.policy_version == "iam.v1"
    assert ex.workflow_instance_id == exe.instance_id(tid, ex.id) and ex.trace_id == TRACE
    before_seq = _max_seq(x)
    engineering_worker.advance_pending(x.Session, runtime=rt_for(x))
    assert get_correlation_id() == ""
    new = _audit_after(x, before_seq)
    assert new and {e.correlation_id for e in new} == {"corr-exec-00001"}
