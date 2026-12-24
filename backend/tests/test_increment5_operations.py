"""Increment 5: tenant kill-switch admin API, bounded Prometheus instrumentation, log formatter, small defect fixes.

`env` runs on SQLite and, with TEST_DATABASE_URL, on real PostgreSQL (see conftest).
"""
import json
import logging

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from aurora.agent import Agent
from aurora.contracts import AgentResult

import app.agent_kernel as agent_kernel
import app.metrics as metrics
from app.agent_kernel import get_agent_kernel
from app.api import app
from app.db import get_db
from app.enterprise_core import enforce_rls_role, relay_outbox_events_once, verify_audit_chain
from app.kernel_stores import KernelStores, metadata
from app.metrics import DbGaugesCollector
from app.models import EnterpriseAuditEvent, OutboxEvent
from tests.test_enterprise_core import env  # noqa: F401  (fixture)
from tests.test_enterprise_increment2 import FakeRedis, create_task
from tests.test_kernel_integration import EchoAgent, _manifest, build_kernel, run
from tests.test_persistence_increment4 import role_env  # noqa: F401  (fixture, PostgreSQL only)

KS = "/api/v1/organizations/{}/agent-kill-switch"


def val(name, labels=None):
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


class BoomAgent(EchoAgent):
    agent_id = "boom_agent"

    async def execute(self, task, context):
        raise RuntimeError("secret internal detail")


def _kernel_with(stores_factory=None):
    k = build_kernel()
    k.manifests.register(_manifest("boom_agent", "0.1.0"), "service:registrar")
    for step in ("validate", "approve", "activate"):
        getattr(k.manifests, step)("boom_agent", "0.1.0", "service:approver")
    k.agents.register(BoomAgent())
    if stores_factory is not None:
        k.stores = KernelStores(stores_factory)
    return k


@pytest.fixture
def kk(env):
    """Persistent-mode kernel (kernel stores on the test database) + tasks in both orgs."""
    client, ids, h, Session = env
    engine = Session.kw["bind"]
    if engine.dialect.name != "postgresql":
        metadata.create_all(engine)       # kernel tables are on a private MetaData (migration 0027 makes them on PG)
    kernel = _kernel_with(Session)
    app.dependency_overrides[get_agent_kernel] = lambda: kernel
    yield client, ids, h, Session, kernel
    app.dependency_overrides.pop(get_agent_kernel, None)


def _audit(Session, org, action):
    db = Session()
    try:
        return [json.loads(r.details) for r in db.query(EnterpriseAuditEvent).filter_by(organization_id=org, action=action)]
    finally:
        db.close()


# ----------------------------------------------------------------------------------------------- kill switch API
def test_kill_switch_authz_roles_and_unauthenticated(kk):
    client, ids, h, Session, kernel = kk
    url = KS.format(ids["a"])
    assert client.get(url).status_code == 401
    assert client.put(url, json={"active": True, "reason": "incident"}).status_code == 401
    assert client.get(url, headers=h["viewer_a"]).status_code == 200          # agents.read
    for who in ("viewer_a", "manager_a"):                                       # no agents.manage
        r = client.put(url, json={"active": True, "reason": "incident"}, headers=h[who])
        assert r.status_code == 403 and r.json()["code"] == "permission_denied"
    assert client.put(KS.format(ids["a"]), json={"active": True, "reason": "incident"}, headers=h["owner_b"]).status_code == 404
    assert client.get(url, headers=h["admin_a"]).json()["active"] is False
    assert kernel.stores.kill_switches.is_tenant(str(ids["a"])) is False


def test_kill_switch_on_off_audit_outbox_and_isolation(kk):
    client, ids, h, Session, kernel = kk
    a, b = ids["a"], ids["b"]
    on0 = val("aurora_kill_switch_changes_total", {"scope": "tenant", "state": "on"})
    off0 = val("aurora_kill_switch_changes_total", {"scope": "tenant", "state": "off"})
    r = client.put(KS.format(a), json={"active": True, "reason": "runaway agent"}, headers=h["admin_a"])
    assert r.status_code == 200, r.text
    assert r.json() == {"scope": "tenant", "organization_id": a, "active": True, "previous_active": False,
                        "changed": True, "persistence": "database"}
    g = client.get(KS.format(a), headers=h["owner_a"]).json()
    assert g["active"] is True and g["global_active"] is False and g["persistence"] == "database"
    assert kernel.stores.kill_switches.is_tenant(str(a)) is True              # the row the ToolGateway reads
    assert kernel.stores.kill_switches.is_tenant(str(b)) is False             # other tenant untouched
    assert client.get(KS.format(b), headers=h["owner_b"]).json()["active"] is False
    ev = _audit(Session, a, "agent.kill_switch.changed")
    assert ev == [{"changed": True, "persistence": "database", "previous": "off", "reason": "runaway agent",
                   "scope": "tenant", "state": "on"}]
    db = Session()
    out = [o for o in db.query(OutboxEvent).filter_by(organization_id=a, event_type="aurora.agent.kill_switch.changed.v1")]
    assert len(out) == 1 and out[0].aggregate_id == f"tenant:{a}" and json.loads(out[0].payload)["state"] == "on"
    assert verify_audit_chain(db, a)["valid"]
    db.close()
    # idempotent set: audited, but not counted as a change
    r = client.put(KS.format(a), json={"active": True, "reason": "still on"}, headers=h["admin_a"])
    assert r.json()["changed"] is False and r.json()["previous_active"] is True
    assert val("aurora_kill_switch_changes_total", {"scope": "tenant", "state": "on"}) == on0 + 1
    assert len(_audit(Session, a, "agent.kill_switch.changed")) == 2
    r = client.put(KS.format(a), json={"active": False, "reason": "resolved"}, headers=h["owner_a"])
    assert r.json()["changed"] is True and r.json()["active"] is False
    assert kernel.stores.kill_switches.is_tenant(str(a)) is False
    assert val("aurora_kill_switch_changes_total", {"scope": "tenant", "state": "off"}) == off0 + 1


def test_kill_switch_body_validation(kk):
    client, ids, h, _, _ = kk
    url = KS.format(ids["a"])
    for body in ({"active": True}, {"active": True, "reason": "x"}, {"active": "maybe", "reason": "abcd"},
                 {"active": True, "reason": "abcd", "tenant_id": "2"}, {"active": True, "reason": "x" * 501}):
        r = client.put(url, json=body, headers=h["admin_a"])
        assert r.status_code == 422 and r.json()["code"] == "validation_error", body
    assert client.get(url, headers=h["admin_a"]).json()["active"] is False


def test_kill_switch_change_is_atomic_with_audit_and_outbox(kk, monkeypatch):
    client, ids, h, Session, kernel = kk
    import app.kill_switch_api as ksa

    def boom(*a, **k):
        raise RuntimeError("outbox down")
    monkeypatch.setattr(ksa, "enqueue_outbox_event", boom)
    with pytest.raises(RuntimeError):
        client.put(KS.format(ids["a"]), json={"active": True, "reason": "incident"}, headers=h["admin_a"])
    assert kernel.stores.kill_switches.is_tenant(str(ids["a"])) is False      # state change rolled back with the rest
    assert _audit(Session, ids["a"], "agent.kill_switch.changed") == []


def test_kill_switch_in_process_memory_mode(env):
    client, ids, h, Session = env
    kernel = build_kernel()                                                      # stores=None
    app.dependency_overrides[get_agent_kernel] = lambda: kernel
    try:
        r = client.put(KS.format(ids["a"]), json={"active": True, "reason": "incident"}, headers=h["admin_a"])
        assert r.status_code == 200 and r.json()["persistence"] == "process_memory" and r.json()["changed"] is True
        g = client.get(KS.format(ids["a"]), headers=h["admin_a"]).json()
        assert g["active"] is True and g["global_active"] is None
        assert client.get(KS.format(ids["b"]), headers=h["owner_b"]).json()["active"] is False
        assert len(_audit(Session, ids["a"], "agent.kill_switch.changed")) == 1
        client.put(KS.format(ids["a"]), json={"active": False, "reason": "resolved"}, headers=h["admin_a"])
        assert client.get(KS.format(ids["a"]), headers=h["admin_a"]).json()["active"] is False
    finally:
        app.dependency_overrides.pop(get_agent_kernel, None)


def test_no_global_kill_switch_endpoint():
    paths = {getattr(r, "path", "") for r in app.routes}
    assert not [p for p in paths if "kill" in p and "{organization_id}" not in p]


# ------------------------------------------------------------------------------------------ agent execution metrics
def test_agent_execution_metrics_status_code_and_duration(kk):
    client, ids, h, Session, kernel = kk
    task = None
    from app.models import Membership, Task
    db = Session()
    uid = db.query(Membership).filter_by(company_id=ids["a"], role="owner").first().user_id
    from tests.task_state_helpers import make_task
    t = make_task(db, company_id=ids["a"], title="t", status="approved", created_by=uid)
    db.commit(); task = t.id; db.close()

    def n(status, code):
        return val("aurora_agent_executions_total", {"status": status, "code": code})
    ok0, blocked0, failed0 = n("succeeded", "none"), n("blocked", "agent_not_active"), n("failed", "agent_execution_failed")
    dur0 = val("aurora_agent_execution_duration_seconds_count", {"status": "succeeded"})
    assert run(client, ids["a"], h["admin_a"], task, key="m-key-00001").status_code == 201
    assert run(client, ids["a"], h["admin_a"], task, key="m-key-00001").headers["idempotent-replay"] == "true"
    assert run(client, ids["a"], h["admin_a"], task, agent="idle_agent", key="m-key-00002").status_code == 409
    r = run(client, ids["a"], h["admin_a"], task, agent="boom_agent", key="m-key-00003")
    assert r.status_code == 201 and r.json()["status"] == "failed"              # contract unchanged: failed run is a 201
    assert "secret internal detail" not in r.text
    assert n("succeeded", "none") == ok0 + 1                                    # the idempotent replay is not counted
    assert n("blocked", "agent_not_active") == blocked0 + 1
    assert n("failed", "agent_execution_failed") == failed0 + 1
    assert val("aurora_agent_execution_duration_seconds_count", {"status": "succeeded"}) == dur0 + 1


def test_agent_metric_labels_are_bounded():
    before = val("aurora_agent_executions_total", {"status": "other", "code": "other"})
    metrics.record_agent_execution("weird-status", "free text with org 42", 0.01)
    assert val("aurora_agent_executions_total", {"status": "other", "code": "other"}) == before + 1


# ------------------------------------------------------------------------------------------------ outbox relay
class RaisingRedis(FakeRedis):
    def __init__(self, exc):
        super().__init__()
        self.exc = exc

    def xadd(self, stream, fields, **kw):
        raise self.exc


def test_relay_counters_published_transient_and_poison(env):
    client, ids, h, Session = env
    create_task(client, ids["a"], h["admin_a"])
    db = Session()
    t0 = val("aurora_outbox_publish_failures_total", {"kind": "transient"})
    p0 = val("aurora_outbox_publish_failures_total", {"kind": "poison"})
    ok0 = val("aurora_outbox_published_total")
    with pytest.raises(ConnectionError):
        relay_outbox_events_once(db, RaisingRedis(ConnectionError("down")))
    with pytest.raises(ValueError):
        relay_outbox_events_once(db, RaisingRedis(ValueError("bad event")))
    assert val("aurora_outbox_publish_failures_total", {"kind": "transient"}) == t0 + 1
    assert val("aurora_outbox_publish_failures_total", {"kind": "poison"}) == p0 + 1
    assert val("aurora_outbox_published_total") == ok0
    sent = relay_outbox_events_once(db, FakeRedis())
    assert sent >= 1 and val("aurora_outbox_published_total") == ok0 + sent
    db.close()


def test_relay_loop_records_failure_and_last_success(env):
    client, ids, h, Session = env
    from app.outbox_relay import run_relay_loop
    fails0 = val("aurora_outbox_relay_loop_failures_total")

    def iterations(n):
        calls = {"n": 0}

        def should_stop():
            calls["n"] += 1
            return calls["n"] > n
        return should_stop
    run_relay_loop(Session, RaisingRedis(ConnectionError("x")), iterations(2), sleep=lambda s: None)  # empty queue: ok
    assert val("aurora_outbox_relay_last_success_timestamp_seconds") > 0
    assert val("aurora_outbox_relay_loop_failures_total") == fails0

    class BrokenDb:
        def get_bind(self):
            raise RuntimeError("db down")

        def rollback(self): pass

        def close(self): pass
    run_relay_loop(BrokenDb, FakeRedis(), iterations(1), sleep=lambda s: None)
    assert val("aurora_outbox_relay_loop_failures_total") == fails0 + 1


# ----------------------------------------------------------------------------------------- scrape-time DB gauges
def _gauges(collector):
    out = {}
    for fam in collector.collect():
        for s in fam.samples:
            out[(s.name, tuple(sorted(s.labels.items())))] = s.value
    return out


def test_db_gauges_outbox_backlog_dead_letters_and_kill_switches(kk):
    client, ids, h, Session, kernel = kk
    c = DbGaugesCollector(Session, cache_seconds=0)
    g = _gauges(c)
    assert g[("aurora_outbox_unpublished_events", ())] == 0 and g[("aurora_outbox_oldest_unpublished_age_seconds", ())] == 0
    assert g[("aurora_db_gauges_scrape_ok", ())] == 1 and g[("aurora_kill_switch_active", (("scope", "global"),))] == 0
    create_task(client, ids["a"], h["admin_a"], key="g-key-00001")
    create_task(client, ids["b"], h["owner_b"], key="g-key-00002")
    g = _gauges(c)
    assert g[("aurora_outbox_unpublished_events", ())] == 2                    # cluster-wide, not per tenant
    assert g[("aurora_outbox_oldest_unpublished_age_seconds", ())] >= 0
    assert g[("aurora_outbox_dead_lettered_events", ())] == 0
    db = Session()
    first = db.query(OutboxEvent).order_by(OutboxEvent.created_at).first()
    db.execute(text("UPDATE outbox_events SET dead_lettered_at = :n WHERE id = :i"),
               {"n": first.created_at, "i": first.id})
    db.commit(); db.close()
    g = _gauges(c)
    assert g[("aurora_outbox_unpublished_events", ())] == 1 and g[("aurora_outbox_dead_lettered_events", ())] == 1
    client.put(KS.format(ids["a"]), json={"active": True, "reason": "incident"}, headers=h["admin_a"])
    client.put(KS.format(ids["b"]), json={"active": True, "reason": "incident"}, headers=h["owner_b"])
    g = _gauges(c)
    assert g[("aurora_kill_switch_active", (("scope", "tenant"),))] == 2       # a COUNT of tenants, never ids
    assert g[("aurora_kill_switch_active", (("scope", "global"),))] == 0
    assert all("organization" not in k for key in g for k in dict(key[1]))


def test_db_gauges_degrade_without_breaking_scrape():
    def broken():
        raise RuntimeError("db unreachable")
    g = _gauges(DbGaugesCollector(broken, cache_seconds=0))
    assert g == {("aurora_db_gauges_scrape_ok", ()): 0}
    # and the real registry still renders
    from prometheus_client import generate_latest
    assert b"aurora_outbox_published_total" in generate_latest()


def test_db_gauges_cached_between_scrapes():
    calls = []

    def factory():
        calls.append(1)
        raise RuntimeError("x")
    c = DbGaugesCollector(factory, cache_seconds=60)
    _gauges(c); _gauges(c); _gauges(c)
    assert len(calls) == 1


# ----------------------------------------------------------------------------------------------------- RLS check
def test_rls_check_gauges():
    eng = create_engine("sqlite://", poolclass=StaticPool)
    assert enforce_rls_role(eng, "test") == []
    assert val("aurora_rls_check_ok") == 1 and val("aurora_rls_check_problems", {"problem": "bypassrls"}) == 0
    dead = create_engine("postgresql+psycopg://u:p@127.0.0.1:1/db", connect_args={"connect_timeout": 2})
    assert enforce_rls_role(dead, "development") == []
    assert val("aurora_rls_check_ok") == 0 and val("aurora_rls_check_problems", {"problem": "check_failed"}) == 1
    with pytest.raises(RuntimeError):
        enforce_rls_role(dead, "production")
    assert val("aurora_rls_check_ok") == 0
    metrics.record_rls_check(["rls_not_forced:tasks", "superuser"])
    assert val("aurora_rls_check_problems", {"problem": "rls_not_forced"}) == 1
    assert val("aurora_rls_check_problems", {"problem": "superuser"}) == 1
    assert val("aurora_rls_check_problems", {"problem": "check_failed"}) == 0
    metrics.record_rls_check([])
    assert val("aurora_rls_check_ok") == 1
    dead.dispose(); eng.dispose()


# ------------------------------------------------------------------------------------------------ problem counter
def test_problem_responses_counted_by_code(env):
    client, ids, h, _ = env
    nf0 = val("aurora_problem_responses_total", {"code": "organization_not_found"})
    pd0 = val("aurora_problem_responses_total", {"code": "permission_denied"})
    assert client.put(KS.format(ids["a"]), json={"active": True, "reason": "abcd"}, headers=h["owner_b"]).status_code == 404
    assert client.put(KS.format(ids["a"]), json={"active": True, "reason": "abcd"}, headers=h["viewer_a"]).status_code == 403
    assert val("aurora_problem_responses_total", {"code": "organization_not_found"}) == nf0 + 1
    assert val("aurora_problem_responses_total", {"code": "permission_denied"}) == pd0 + 1


def test_problem_code_label_is_bounded(monkeypatch):
    assert metrics.problem_code_label(None, 404) == "http_404"
    assert metrics.problem_code_label(None, 418) == "http_other"
    assert metrics.problem_code_label("Bad Code With Spaces and user 42", 400) == "other"
    assert metrics.problem_code_label("x" * 200, 400) == "other"
    monkeypatch.setattr(metrics, "_seen_codes", {f"code_{i}" for i in range(metrics._MAX_DISTINCT_CODES)})
    assert metrics.problem_code_label("brand_new_code", 400) == "other"
    assert metrics.problem_code_label("code_3", 400) == "code_3"


# ------------------------------------------------------------------------------------------------- JSON log format
def _format(**kw):
    from app.observability import JsonLogFormatter
    rec = logging.LogRecord("t", logging.WARNING, __file__, 1, "msg %s", ("x",), None)
    for k, v in kw.items():
        setattr(rec, k, v)
    return json.loads(JsonLogFormatter().format(rec))


def test_json_formatter_extra_fields_and_correlation_id():
    base = _format()
    assert base["message"] == "msg x" and "correlation_id" not in base          # existing shape preserved
    assert set(base) == {"timestamp", "level", "logger", "message"}
    from app.problem import _correlation_id
    tok = _correlation_id.set("corr-id-12345")
    try:
        out = _format(event="agent.kill_switch.changed", organization_id=7, obj=object(), message_override=None)
    finally:
        _correlation_id.reset(tok)
    assert out["correlation_id"] == "corr-id-12345" and out["event"] == "agent.kill_switch.changed"
    assert out["organization_id"] == 7 and isinstance(out["obj"], str)          # non-serialisable -> str, no crash
    assert _format(level="spoof")["level"] == "WARNING"                          # extras never overwrite core fields


# ------------------------------------------------------------------------------------------------ defect fixes
def test_scheduled_backup_checksum_file_ends_with_a_real_newline(tmp_path, monkeypatch):
    import scheduled_backup as sb
    monkeypatch.setenv("DATABASE_URL", "postgresql://x")
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path))
    monkeypatch.setattr(sb, "backup_database", lambda url, path: path.write_bytes(b"dump"))
    monkeypatch.setattr(sb, "verify_backup", lambda path: {"size_bytes": 4, "toc_entries": 1})
    archive = sb.run_once()
    raw = archive.with_suffix(archive.suffix + ".sha256").read_bytes()
    assert raw.endswith(b"\n") and b"\\n" not in raw
    assert raw.decode().split() == [__import__("hashlib").sha256(b"dump").hexdigest(), archive.name]


def test_worker_exporter_logs_and_counts_collection_errors(monkeypatch, caplog):
    import worker_metrics_exporter as wme

    class Stop(Exception):
        pass

    def boom(client):
        raise ConnectionError("redis down")
    monkeypatch.setattr(wme, "redis_client", lambda: object())
    monkeypatch.setattr(wme, "start_http_server", lambda port: None)
    monkeypatch.setattr(wme, "collect", boom)

    def stop(_):
        raise Stop
    monkeypatch.setattr(wme.time, "sleep", stop)
    before = val("aurora_worker_exporter_errors_total")
    with caplog.at_level(logging.ERROR, logger="ai_business_os.worker_metrics_exporter"):
        with pytest.raises(Stop):
            wme.main()
    assert val("aurora_worker_exporter_errors_total") == before + 1 and val("aurora_worker_exporter_redis_up") == 0
    assert any("collection failed" in r.getMessage() and r.exc_info for r in caplog.records)


# ----------------------------------------------------------------------------- PostgreSQL: real NOBYPASSRLS app role
def test_pg_kill_switch_and_gauges_as_nobypassrls_role(role_env):
    client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role = role_env
    a, b = ids["a"], ids["b"]
    kernel = _kernel_with(AppSession)                          # kernel state on the restricted role's sessions
    app.dependency_overrides[get_agent_kernel] = lambda: kernel
    create_task(client, a, h["admin_a"], key="r-key-00001")
    create_task(client, b, h["owner_b"], key="r-key-00002")
    r = client.put(KS.format(a), json={"active": True, "reason": "incident"}, headers=h["admin_a"])
    assert r.status_code == 200 and r.json()["changed"] is True
    with owner_engine.connect() as c:
        rows = c.execute(text("SELECT scope, tenant_id, active FROM kernel_kill_switches")).all()
    assert [tuple(x) for x in rows] == [("tenant", str(a), True)]
    assert client.get(KS.format(b), headers=h["owner_b"]).json()["active"] is False
    # scrape-time gauges run UNSCOPED as the restricted role and still see the whole cluster (policies allow it)
    g = _gauges(DbGaugesCollector(AppSession, cache_seconds=0))
    assert g[("aurora_db_gauges_scrape_ok", ())] == 1
    assert g[("aurora_outbox_unpublished_events", ())] >= 3                    # 2 tasks + kill-switch event, both orgs
    assert g[("aurora_kill_switch_active", (("scope", "tenant"),))] == 1
