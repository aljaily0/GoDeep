"""Phase 1: every legacy task endpoint is governed by app.task_lifecycle (events + chained audit + outbox), legacy
audit_logs rows keep being written, DELETE is refused, edits never reopen a closed task, external AI is reachable only through the AI Gateway (nothing configured => denied), and
audit_logs is tenant-isolated by the database (PostgreSQL, NOSUPERUSER NOBYPASSRLS role).
"""
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.config import settings
from app.enterprise_core import RLS_PROTECTED_TABLES, rls_policy_problems, rls_role_problems
from app.models import AuditLog, EnterpriseAuditEvent, OutboxEvent, Task, TaskComment, TaskEvent
from tests.test_enterprise_core import env  # noqa: F401  (fixture used by sw)
from tests.test_legacy_software_rls_increment7 import sw, sw_role  # noqa: F401  (fixtures)
from tests.test_legacy_tasks_rls_increment8 import AI_MARK, C, mk_approved, mk_task


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", None)
    monkeypatch.setattr(settings, "openai_model", None)
    monkeypatch.setattr(settings, "allow_legacy_agent_run", True)


def ev(Session, tid):
    db = Session()
    try:
        return [(e.operation, e.to_state) for e in
                db.execute(select(TaskEvent).where(TaskEvent.task_id == tid).order_by(TaskEvent.seq)).scalars()]
    finally:
        db.close()


def legacy_audit(Session, org, tid):
    db = Session()
    try:
        return [a.action for a in db.query(AuditLog).filter_by(company_id=org, entity_type="task", entity_id=str(tid))
                .order_by(AuditLog.id)]
    finally:
        db.close()


def chain(Session, org):
    db = Session()
    try:
        return [e.action for e in db.query(EnterpriseAuditEvent).filter_by(organization_id=org).order_by(EnterpriseAuditEvent.seq)]
    finally:
        db.close()


def outbox(Session, org):
    db = Session()
    try:
        return [e.event_type for e in db.query(OutboxEvent).filter_by(organization_id=org)]
    finally:
        db.close()


def state(Session, tid):
    db = Session()
    try:
        t = db.get(Task, tid)
        return t.status, t.journey_state
    finally:
        db.close()


def test_create_review_workflow_paths_write_events_chain_outbox_and_legacy_audit(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    base = C.format(c=a)
    t = mk_task(client, a, h["owner_a"], "Legacy flow")["id"]
    assert ev(Session, t) == [("created", "CREATED")] and legacy_audit(Session, a, t) == ["task.created"]
    assert client.post(f"{base}/tasks/{t}/approve", headers=h["manager_a"]).status_code == 200
    assert client.post(f"{base}/tasks/{t}/start", headers=h["operator_a"]).status_code == 200
    assert client.post(f"{base}/tasks/{t}/complete", headers=h["operator_a"]).status_code == 200
    assert ev(Session, t) == [("created", "CREATED"), ("approved", "APPROVED"), ("started", "EXECUTING"),
                              ("completed", "COMPLETED")]
    assert state(Session, t) == ("completed", "COMPLETED")
    # the legacy audit_logs rows that execution-history / lifecycle-summary read are unchanged
    assert legacy_audit(Session, a, t) == ["task.created", "task.approved", "task.workflow.in_progress",
                                           "task.workflow.completed"]
    assert {"task.approved", "task.started", "task.completed"} <= set(chain(Session, a))
    assert {"aurora.task.approved.v1", "aurora.task.started.v1", "aurora.task.completed.v1"} <= set(outbox(Session, a))
    # the legacy read models still see it
    hist = client.get(f"{base}/tasks/execution-history", headers=h["viewer_a"]).json()
    assert "items" in hist
    r = client.post(f"{base}/tasks/lifecycle-summary", json={"task_ids": [t]}, headers=h["viewer_a"])
    assert r.status_code == 200 and r.json()["items"][0]["found"] is True


def test_reject_status_route_complete_after_review_and_bulk_paths(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    base = C.format(c=a)
    rej = mk_task(client, a, h["operator_a"], "To reject")["id"]
    assert client.post(f"{base}/tasks/{rej}/reject", headers=h["admin_a"]).status_code == 200
    assert state(Session, rej) == ("rejected", "REJECTED") and ev(Session, rej)[-1] == ("rejected", "REJECTED")
    assert "task.rejected" in chain(Session, a) and legacy_audit(Session, a, rej)[-1] == "task.rejected"
    # /status
    t2 = mk_approved(client, a, h["owner_a"], h["admin_a"], "Status route")
    assert client.post(f"{base}/tasks/{t2}/status", json={"status": "in_progress"}, headers=h["operator_a"]).status_code == 200
    assert client.post(f"{base}/tasks/{t2}/status", json={"status": "in_progress"}, headers=h["operator_a"]).status_code == 200  # legacy no-op
    assert ev(Session, t2) == [("created", "CREATED"), ("approved", "APPROVED"), ("started", "EXECUTING")]
    # complete-after-review
    db = Session(); db.add(TaskComment(company_id=a, task_id=t2, user_id=1, body=AI_MARK + "\n\nout")); db.commit(); db.close()
    assert client.post(f"{base}/tasks/{t2}/complete-after-review", headers=h["operator_a"]).status_code == 200
    assert ev(Session, t2)[-1] == ("completed_after_review", "COMPLETED") and state(Session, t2) == ("completed", "COMPLETED")
    # start-bulk, internal report, internal action
    t3 = mk_approved(client, a, h["owner_a"], h["admin_a"], "Bulk start")
    assert client.post(f"{base}/tasks/start-bulk", json={"task_ids": [t3]}, headers=h["manager_a"]).status_code == 200
    assert ev(Session, t3)[-1] == ("started", "EXECUTING")
    t4 = mk_approved(client, a, h["owner_a"], h["admin_a"], "Monthly report", description="summary")
    assert client.post(f"{base}/tasks/run-internal-reports", json={"task_ids": [t4]}, headers=h["operator_a"]).json()["succeeded"] == 1
    assert ev(Session, t4)[-1] == ("started", "EXECUTING")
    t5 = mk_approved(client, a, h["owner_a"], h["admin_a"], "Make customer", action_directive="ACTION: create_customer\nNAME: Acme Ltd")
    assert client.post(f"{base}/tasks/run-internal-actions", json={"task_ids": [t5]}, headers=h["operator_a"]).json()["succeeded"] == 1
    assert ev(Session, t5)[-1] == ("started", "EXECUTING")


def test_edit_of_approved_task_requires_rereview_and_rejected_cannot_be_edited(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    base = C.format(c=a)
    t = mk_approved(client, a, h["owner_a"], h["admin_a"], "Edit me")
    r = client.patch(f"{base}/tasks/{t}", json={"title": "Edit me v2"}, headers=h["owner_a"])
    assert r.status_code == 200 and r.json()["status"] == "pending"
    assert state(Session, t) == ("pending", "AWAITING_APPROVAL") and ev(Session, t)[-1] == ("content_changed", "AWAITING_APPROVAL")
    assert client.post(f"{base}/tasks/{t}/approve", headers=h["admin_a"]).status_code == 200
    # a no-change PATCH keeps the state
    assert client.patch(f"{base}/tasks/{t}", json={"title": "Edit me v2"}, headers=h["owner_a"]).status_code == 200
    assert state(Session, t) == ("approved", "APPROVED")
    # a rejected task: content edits are refused until an explicit reopen; status cannot ride along
    r2 = mk_task(client, a, h["operator_a"], "Will be rejected")["id"]
    client.post(f"{base}/tasks/{r2}/reject", headers=h["admin_a"])
    r = client.patch(f"{base}/tasks/{r2}", json={"title": "sneaky", "status": "pending"}, headers=h["owner_a"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "task_reopen_required"
    assert state(Session, r2) == ("rejected", "REJECTED")
    r = client.patch(f"{base}/tasks/{t}", json={"status": "completed"}, headers=h["owner_a"])      # status is not patchable
    assert r.status_code == 200 and state(Session, t) == ("approved", "APPROVED")


def test_delete_is_refused_for_every_role_and_cross_tenant_is_404(sw):
    client, ids, h, Session = sw
    a, b = ids["a"], ids["b"]
    t = mk_task(client, a, h["owner_a"], "Keep me")["id"]
    for who in ("owner_a", "admin_a", "manager_a"):
        r = client.delete(f"{C.format(c=a)}/tasks/{t}", headers=h[who])
        assert r.status_code == 409 and r.json()["detail"]["code"] == "task_has_history", who
    assert client.delete(f"{C.format(c=a)}/tasks/{t}", headers=h["viewer_a"]).status_code == 403
    assert client.delete(f"{C.format(c=b)}/tasks/{t}", headers=h["owner_b"]).status_code == 404
    assert client.delete(f"{C.format(c=a)}/tasks/{t}", headers=h["owner_b"]).status_code == 404
    assert state(Session, t) == ("pending", "CREATED") and ev(Session, t) == [("created", "CREATED")]
    assert "task.deleted" not in legacy_audit(Session, a, t)


def test_creation_paths_record_created_events(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    base = C.format(c=a)
    r = client.post(f"{base}/planning/generate", json={"goal": "plan something big"}, headers=h["owner_a"])
    assert r.status_code == 200 and r.json()["source"] == "local_fallback" and r.json()["tasks"]
    for t in r.json()["tasks"]:
        assert ev(Session, t["id"]) == [("created", "CREATED")]
    body = {"request_id": "req-gov-plan-1", "goal": "grow the revenue", "tasks": [{"title": "Plan A"}, {"title": "Plan B"}]}
    r = client.post(f"{base}/ai-ceo/plans/approve", json=body, headers=h["owner_a"])
    assert r.status_code == 200
    for t in r.json()["tasks"]:
        assert ev(Session, t["id"]) == [("created", "CREATED")]


def test_workflow_overview_transitions_are_derived_from_the_single_table(sw):
    client, ids, h, Session = sw
    d = client.get(f"{C.format(c=ids['a'])}/workflow/overview", headers=h["viewer_a"]).json()
    tr = d["transitions"]
    assert set(tr) == {"pending", "approved", "in_progress", "completed", "rejected"}
    assert {"approved", "rejected"} <= set(tr["pending"]) and "in_progress" in tr["approved"] and "completed" in tr["in_progress"]
    assert tr["completed"] == [] and tr["rejected"] == []                  # closed: only the governed reopen leaves it
    assert d["journey_transitions"]["REJECTED"] == [] and d["governed_operations"]["reopen"]["to"] == "CREATED"


# ------------------------------------------------------------------------------------------ external AI containment
@pytest.fixture
def armed_openai(monkeypatch):
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise AssertionError("external OpenAI client constructed")
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=boom))
    monkeypatch.setattr(settings, "openai_api_key", "sk-dummy-legacy-key-123456")
    monkeypatch.setattr(settings, "openai_model", "dummy-model")
    return calls


def test_execute_bulk_fails_closed_before_any_write(sw, armed_openai, caplog):
    client, ids, h, Session = sw
    a = ids["a"]
    t = mk_approved(client, a, h["owner_a"], h["admin_a"], "Needs AI output")
    before_ev, before_chain = ev(Session, t), len(chain(Session, a))
    r = client.post(f"{C.format(c=a)}/tasks/execute-bulk", json={"task_ids": [t]}, headers=h["operator_a"])
    assert r.status_code == 503 and r.json()["detail"]["code"] == "external_ai_disabled"
    assert "sk-dummy" not in r.text and "sk-dummy" not in caplog.text
    assert armed_openai == []                                             # no client was ever constructed
    assert state(Session, t) == ("approved", "APPROVED") and ev(Session, t) == before_ev     # no transition
    db = Session(); assert db.query(TaskComment).filter_by(task_id=t).count() == 0; db.close()   # no comment
    assert "task.ai_output_generated" not in chain(Session, a) and "task.ai_output_generated" not in legacy_audit(Session, a, t)
    # fail-closed also for unknown/missing tasks and without any key configured (no information leaks, always 503)
    assert client.post(f"{C.format(c=a)}/tasks/execute-bulk", json={"task_ids": [999999]}, headers=h["operator_a"]).status_code == 503
    assert client.post(f"{C.format(c=a)}/tasks/execute-bulk", json={"task_ids": [t]}, headers=h["viewer_a"]).status_code == 403


def test_make_plan_uses_local_fallback_without_a_configured_provider(sw, armed_openai):
    client, ids, h, Session = sw
    base = C.format(c=ids["a"])
    r = client.post(f"{base}/ai-ceo/plans/preview", json={"goal": "grow the revenue"}, headers=h["operator_a"])
    assert r.status_code == 200 and r.json()["source"] == "local_fallback" and 3 <= len(r.json()["tasks"]) <= 7
    r = client.post(f"{base}/planning/generate", json={"goal": "plan something big"}, headers=h["owner_a"])
    assert r.status_code == 200 and r.json()["source"] == "local_fallback"
    assert armed_openai == []
    from app import api
    assert api.make_plan("goal of the day", "ops", [])[1] == "local_fallback"
    # a key alone never enables anything: the gateway has no provider, so the refusal is recorded and the plan is local
    r = client.post(f"{base}/ai-ceo/plans/preview", json={"goal": "grow the revenue"}, headers=h["operator_a"])
    assert r.json()["fallback_reason"] == "no_authorized_provider" and r.json()["ai_request_id"]


# ----------------------------------------------------------------------------------- audit_logs isolation (PostgreSQL)
def _owner_count(owner_engine, sql, **p):
    with owner_engine.begin() as c:
        c.execute(text("SELECT set_config('app.rls_system', 'on', true)"))
        return c.execute(text(sql), p).scalar()


def test_pg_audit_logs_is_tenant_isolated_for_the_app_role_and_legacy_writers_still_work(sw_role):
    client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role, _ = sw_role
    a, b = ids["a"], ids["b"]
    assert "audit_logs" in RLS_PROTECTED_TABLES
    with app_engine.connect() as c:
        assert rls_role_problems(c) == [] and rls_policy_problems(c) == []
    # writers that never opened a tenant context (require_company handlers) and the cross-tenant security stream
    for org, who in ((a, "owner_a"), (b, "owner_b")):
        base = C.format(c=org)
        assert client.post(f"{base}/departments", json={"name": f"Dept {org}"}, headers=h[who]).status_code == 200
        assert client.post(f"{base}/knowledge", json={"title": f"Doc {org}", "body": "body text here"}, headers=h[who]).status_code == 200
        assert mk_task(client, org, h[who], f"Task {org}")["id"]
    assert client.post("/api/companies", json={"name": "Fresh Co"}, headers=h["owner_b"]).status_code == 200
    # the /audit reader shows each tenant only its own rows
    for org, who in ((a, "owner_a"), (b, "owner_b")):
        items = client.get(f"{C.format(c=org)}/audit?limit=100", headers=h[who]).json()["items"]
        actions = {i["action"] for i in items}
        assert {"department.created", "knowledge.created", "task.created"} <= actions and items
        assert any(i["details"].get("title") == f"Task {org}" for i in items if i["action"] == "task.created")
    # cross-tenant security stream: logout writes one row per membership of the user, each under its own company scope
    assert client.post("/api/auth/logout", headers=h["owner_a"]).status_code == 200
    assert _owner_count(owner_engine, "SELECT count(*) FROM audit_logs WHERE action = 'auth.session.logout' AND company_id = :c", c=a) == 1
    assert _owner_count(owner_engine, "SELECT count(*) FROM audit_logs WHERE action = 'company.created'") >= 1
    # database level, application role: no org -> nothing; org A -> only A; cross-tenant insert rejected
    with app_engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM audit_logs")).scalar() == 0
        c.rollback()
        c.execute(text("SELECT set_config('app.current_org_id', :o, true)"), {"o": str(a)})
        rows = c.execute(text("SELECT DISTINCT company_id FROM audit_logs")).all()
        assert rows == [(a,)]
        c.rollback()
    for org_ctx, target in ((a, b), (None, a)):
        with app_engine.connect() as c:
            if org_ctx is not None:
                c.execute(text("SELECT set_config('app.current_org_id', :o, true)"), {"o": str(org_ctx)})
            with pytest.raises(DBAPIError):
                c.execute(text("INSERT INTO audit_logs (company_id, action, entity_type, entity_id, details, created_at) "
                               "VALUES (:c, 'x', 'task', '1', '{}', now())"), {"c": target})
    assert _owner_count(owner_engine, "SELECT count(*) FROM audit_logs WHERE action = 'x'") == 0
    # app-role UPDATE/DELETE across tenants affect nothing
    with app_engine.begin() as c:
        c.execute(text("SELECT set_config('app.current_org_id', :o, true)"), {"o": str(a)})
        assert c.execute(text("DELETE FROM audit_logs WHERE company_id = :b"), {"b": b}).rowcount == 0
        assert c.execute(text("UPDATE audit_logs SET action = 'tamper' WHERE company_id = :b"), {"b": b}).rowcount == 0
    assert _owner_count(owner_engine, "SELECT count(*) FROM audit_logs WHERE company_id = :b", b=b) > 0


def test_legacy_creation_paths_write_chained_audit_and_outbox_once(sw):
    """QA finding (Phase 1): legacy task creation must not bypass the chained audit / outbox. Exactly one
    task.created chained event and one aurora.task.created.v1 outbox event per created task, plus the task_events row."""
    client, ids, h, Session = sw
    a = ids["a"]
    t = mk_task(client, a, h["owner_a"], "Legacy create announces")["id"]
    db = Session()
    try:
        created_chain = db.query(EnterpriseAuditEvent).filter_by(organization_id=a, action="task.created",
                                                                target_type="task", target_id=str(t)).count()
        created_outbox = db.query(OutboxEvent).filter_by(organization_id=a, event_type="aurora.task.created.v1",
                                                         aggregate_type="task", aggregate_id=str(t)).count()
    finally:
        db.close()
    assert (created_chain, created_outbox) == (1, 1)
    assert ev(Session, t) == [("created", "CREATED")] and legacy_audit(Session, a, t) == ["task.created"]
