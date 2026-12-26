"""Increment 8: legacy tasks-family routes (`/api/companies/{id}/tasks...`, workflow, comments, AI-CEO plan/agent routes,
planning, legacy agent run, agent-execution history) on the IAM permission engine and the RLS-scoped session, plus RLS
(migration 0033) on `task_comments`, `agent_executions` and `ai_ceo_plan_approvals`.

Every test runs on in-memory SQLite and, with TEST_DATABASE_URL, on PostgreSQL (`env` fixture of test_enterprise_core).
The role test additionally wires get_db to a NOSUPERUSER NOBYPASSRLS role. Fixtures `sw` / `sw_role` come from the
increment-7 test module (same users plus an `operator_a`).
"""
import io
import json
import zipfile

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.config import settings
from app.enterprise_core import RLS_PROTECTED_TABLES, enforce_rls_role, rls_policy_problems, rls_role_problems, set_rls_org
from app.iam import effective_permissions
from app.models import Agent, EnterpriseAuditEvent, TaskComment
from tests.test_enterprise_core import env  # noqa: F401  (fixture used by sw)
from tests.test_legacy_software_rls_increment7 import sw, sw_role  # noqa: F401  (fixtures)

C = "/api/companies/{c}"
DENIED = "ليست لديك الصلاحية المطلوبة"
NOT_FOUND = "الشركة غير موجودة"
TASK_NOT_FOUND = "المهمة غير موجودة"
NEW_TABLES = ("task_comments", "agent_executions", "ai_ceo_plan_approvals")
TASK_KEYS = {"id", "title", "description", "action_directive", "status", "priority", "created_by", "assigned_to",
             "assigned_agent_id", "due_at", "created_at", "updated_at"}
ROLE_HEADER = {"owner": "owner_a", "admin": "admin_a", "manager": "manager_a", "operator": "operator_a", "viewer": "viewer_a"}
ALL = ("owner", "admin", "manager", "operator", "viewer")
OP4 = ("owner", "admin", "manager", "operator")
OAM = ("owner", "admin", "manager")
AI_MARK = "مخرج مولّد بالذكاء الاصطناعي — يحتاج مراجعة بشرية قبل اعتماده:"


@pytest.fixture(autouse=True)
def _no_ai_provider(monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", None)
    monkeypatch.setattr(settings, "openai_model", None)
    monkeypatch.setattr(settings, "allow_legacy_agent_run", True)


def call(client, method, url, hdrs, body=None):
    fn = getattr(client, method)
    return fn(url, json=body, headers=hdrs) if body is not None else fn(url, headers=hdrs)


def mk_task(client, org, hdrs, title="Task", **extra):
    r = client.post(f"{C.format(c=org)}/tasks", json={"title": title, **extra}, headers=hdrs)
    assert r.status_code == 200, r.text
    return r.json()


def mk_approved(client, org, creator, approver, title="Approved task", **extra):
    t = mk_task(client, org, creator, title, **extra)
    r = client.post(f"{C.format(c=org)}/tasks/{t['id']}/approve", headers=approver)
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text
    return t["id"]


def mk_agent(Session, org, tools, name="agent"):
    db = Session()
    a = Agent(company_id=org, name=name, purpose="ops", allowed_tools_json=json.dumps(tools), is_enabled=True)
    db.add(a); db.commit()
    aid = a.id
    db.close()
    return aid


def audit_actions(Session, org):
    db = Session()
    try:
        return [e.action for e in db.query(EnterpriseAuditEvent).filter_by(organization_id=org).order_by(EnterpriseAuditEvent.seq)]
    finally:
        db.close()


def route_table(org, t, x):
    """(name, method, url, body, roles that were allowed by the legacy `require_company` gate)."""
    b = C.format(c=org)
    return [
        ("dashboard", "get", f"{b}/dashboard", None, ALL),
        ("plans/preview", "post", f"{b}/ai-ceo/plans/preview", {"goal": "grow the revenue"}, OP4),
        ("plans/approve", "post", f"{b}/ai-ceo/plans/approve", {"request_id": "req-matrix-0001", "goal": "grow the revenue", "tasks": [{"title": "Plan task"}]}, OAM),
        ("briefing", "get", f"{b}/ai-ceo/briefing", None, ALL),
        ("tasks list", "get", f"{b}/tasks", None, ALL),
        ("tasks create", "post", f"{b}/tasks", {"title": "Matrix task"}, OP4),
        ("tasks patch", "patch", f"{b}/tasks/{t}", {"title": "Renamed by matrix"}, OP4),
        ("tasks delete", "delete", f"{b}/tasks/{x}", None, OAM),
        ("tasks approve", "post", f"{b}/tasks/{x}/approve", None, OAM),
        ("tasks reject", "post", f"{b}/tasks/{x}/reject", None, OAM),
        ("workflow overview", "get", f"{b}/workflow/overview", None, ALL),
        ("workflow overdue", "get", f"{b}/workflow/overdue", None, ALL),
        ("tasks start", "post", f"{b}/tasks/{t}/start", None, OP4),
        ("tasks complete", "post", f"{b}/tasks/{t}/complete", None, OP4),
        ("assign-tasks", "post", f"{b}/ai-ceo/agents/assign-tasks", {"agent_id": x, "task_ids": [t]}, OP4),
        ("task-queue", "get", f"{b}/ai-ceo/agents/task-queue", None, ALL),
        ("execute-assigned-tasks", "post", f"{b}/ai-ceo/agents/{x}/execute-assigned-tasks", {"request_id": "req-matrix-exec", "task_ids": [t]}, OP4),
        ("agent execution history", "get", f"{b}/ai-ceo/agents/executions", None, OP4),
        ("agents run", "post", f"{b}/agents/{x}/run", {"goal": "make a plan please"}, OP4),
        ("planning/generate", "post", f"{b}/planning/generate", {"goal": "plan something big"}, OAM),
        ("comments list", "get", f"{b}/tasks/{t}/comments", None, ALL),
        ("comments create", "post", f"{b}/tasks/{t}/comments", {"body": "hello"}, OP4),
        ("agent-executions list", "get", f"{b}/agent-executions", None, OAM),
        ("tasks status", "post", f"{b}/tasks/{t}/status", {"status": "in_progress"}, OP4),
        ("complete-after-review", "post", f"{b}/tasks/{t}/complete-after-review", None, OP4),
        ("execute-bulk", "post", f"{b}/tasks/execute-bulk", {"task_ids": [t]}, OP4),
        ("preview-internal-actions", "post", f"{b}/tasks/preview-internal-actions", {"task_ids": [t]}, ALL),
        ("run-internal-actions", "post", f"{b}/tasks/run-internal-actions", {"task_ids": [t]}, OP4),
        ("preview-routing", "post", f"{b}/tasks/preview-routing", {"task_ids": [t]}, ALL),
        ("run-internal-reports", "post", f"{b}/tasks/run-internal-reports", {"task_ids": [t]}, OP4),
        ("export-bulk", "post", f"{b}/tasks/export-bulk", {"task_ids": [t]}, ALL),
        ("execution-history", "get", f"{b}/tasks/execution-history", None, ALL),
        ("lifecycle-summary", "post", f"{b}/tasks/lifecycle-summary", {"task_ids": [t]}, ALL),
        ("start-bulk", "post", f"{b}/tasks/start-bulk", {"task_ids": [t]}, OP4),
    ]


# ----------------------------------------------------------------------------- (a) behaviour unchanged, authorized
def test_authorized_flow_unchanged_shapes_and_status_codes(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    base = C.format(c=a)
    # create (owner + operator), shape, validation
    t1 = mk_task(client, a, h["owner_a"], "  First  ", description="d1", priority="high")
    assert set(t1) == TASK_KEYS and t1["title"] == "First" and t1["status"] == "pending" and t1["priority"] == "high"
    t_op = mk_task(client, a, h["operator_a"], "By operator")
    assert client.post(f"{base}/tasks", json={"title": "x"}, headers=h["owner_a"]).status_code == 422
    r = client.post(f"{base}/tasks", json={"title": "ok title", "assigned_to": 999999}, headers=h["owner_a"])
    assert r.status_code == 422 and r.json() == {"detail": "المستخدم المسند إليه ليس عضوًا في الشركة"}
    # list: every role incl. viewer; filters; invalid status keeps the legacy 422 body
    for who in ("owner_a", "admin_a", "manager_a", "operator_a", "viewer_a"):
        r = client.get(f"{base}/tasks", headers=h[who])
        assert r.status_code == 200 and r.json()["total"] == 2 and set(r.json()) == {"items", "total", "limit", "offset"}, who
    assert client.get(f"{base}/tasks?search=operator", headers=h["viewer_a"]).json()["total"] == 1
    r = client.get(f"{base}/tasks?status=bogus", headers=h["owner_a"])
    assert r.status_code == 422 and r.json() == {"detail": "حالة المهمة غير صحيحة"}
    # patch
    r = client.patch(f"{base}/tasks/{t1['id']}", json={"title": "First renamed"}, headers=h["operator_a"])
    assert r.status_code == 200 and r.json()["title"] == "First renamed"
    assert client.patch(f"{base}/tasks/999999", json={"title": "zzz"}, headers=h["owner_a"]).json() == {"detail": TASK_NOT_FOUND}
    # review: the creator cannot approve their own task unless sole owner (legacy 403 body); another reviewer can
    r = client.post(f"{base}/tasks/{t1['id']}/approve", headers=h["owner_a"])
    assert r.status_code == 403 and r.json() == {"detail": "لا يمكنك اعتماد أو رفض مهمة أنشأتها بنفسك إلا إذا كنت المالك الوحيد للشركة"}
    r = client.post(f"{base}/tasks/{t1['id']}/approve", headers=h["manager_a"])
    assert r.status_code == 200 and r.json()["status"] == "approved"
    assert client.post(f"{base}/tasks/{t1['id']}/approve", headers=h["manager_a"]).status_code == 409
    r = client.post(f"{base}/tasks/{t_op['id']}/reject", headers=h["admin_a"])
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    # editing an approved task's content sends it back to pending
    r = client.patch(f"{base}/tasks/{t1['id']}", json={"priority": "low"}, headers=h["owner_a"])
    assert r.json()["status"] == "pending"
    assert client.post(f"{base}/tasks/{t1['id']}/approve", headers=h["admin_a"]).status_code == 200
    # workflow start/complete by the operator (unassigned task)
    assert client.post(f"{base}/tasks/{t1['id']}/complete", headers=h["operator_a"]).status_code == 409
    r = client.post(f"{base}/tasks/{t1['id']}/start", headers=h["operator_a"])
    assert r.status_code == 200 and r.json()["status"] == "in_progress"
    r = client.post(f"{base}/tasks/{t1['id']}/complete", headers=h["operator_a"])
    assert r.status_code == 200 and r.json()["status"] == "completed"
    # status route
    t2 = mk_approved(client, a, h["owner_a"], h["admin_a"], "Second")
    assert client.post(f"{base}/tasks/{t2}/status", json={"status": "completed"}, headers=h["operator_a"]).status_code == 409
    r = client.post(f"{base}/tasks/{t2}/status", json={"status": "in_progress"}, headers=h["operator_a"])
    assert r.status_code == 200 and r.json()["status"] == "in_progress"
    assert client.post(f"{base}/tasks/{t2}/status", json={"status": "nope"}, headers=h["operator_a"]).status_code == 422
    # comments: operator writes, viewer reads (shape)
    r = client.post(f"{base}/tasks/{t2}/comments", json={"body": "note one"}, headers=h["operator_a"])
    assert r.status_code == 200 and set(r.json()) == {"id", "task_id", "body", "created_at"}
    r = client.get(f"{base}/tasks/{t2}/comments", headers=h["viewer_a"])
    assert r.status_code == 200 and [set(c) for c in r.json()] == [{"id", "user_id", "full_name", "body", "created_at"}]
    assert client.get(f"{base}/tasks/999999/comments", headers=h["viewer_a"]).json() == {"detail": TASK_NOT_FOUND}
    # complete-after-review needs a saved AI output comment
    r = client.post(f"{base}/tasks/{t2}/complete-after-review", headers=h["operator_a"])
    assert r.status_code == 409
    db = Session()
    db.add(TaskComment(company_id=a, task_id=t2, user_id=1, body=AI_MARK + "\n\noutput")); db.commit(); db.close()
    r = client.post(f"{base}/tasks/{t2}/complete-after-review", headers=h["operator_a"])
    assert r.status_code == 200 and set(r.json()) == {"task", "message"} and r.json()["task"]["status"] == "completed"
    # bulk / preview / report routes
    t3 = mk_approved(client, a, h["owner_a"], h["admin_a"], "Monthly report", description="summary")
    t4 = mk_approved(client, a, h["owner_a"], h["admin_a"], "Make customer", action_directive="ACTION: create_customer\nNAME: Acme Ltd")
    r = client.post(f"{base}/tasks/preview-routing", json={"task_ids": [t3, t4]}, headers=h["viewer_a"])
    assert r.status_code == 200 and [i["route"] for i in r.json()["items"]] == ["internal_report", "internal_action"]
    r = client.post(f"{base}/tasks/preview-internal-actions", json={"task_ids": [t4]}, headers=h["viewer_a"])
    assert r.status_code == 200 and r.json()["items"][0]["valid"] is True
    r = client.post(f"{base}/tasks/run-internal-actions", json={"task_ids": [t4]}, headers=h["operator_a"])
    assert r.status_code == 200 and r.json()["succeeded"] == 1, r.text
    assert client.post(f"{base}/tasks/run-internal-actions", json={"task_ids": [t4]}, headers=h["viewer_a"]).status_code == 403
    r = client.post(f"{base}/tasks/run-internal-reports", json={"task_ids": [t3]}, headers=h["operator_a"])
    assert r.status_code == 200 and r.json()["succeeded"] == 1
    r = client.post(f"{base}/tasks/export-bulk", json={"task_ids": [t3]}, headers=h["viewer_a"])
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert "manifest.json" in zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    r = client.post(f"{base}/tasks/lifecycle-summary", json={"task_ids": [t3, 999999]}, headers=h["viewer_a"])
    assert r.status_code == 200 and [i["found"] for i in r.json()["items"]] == [True, False]
    r = client.get(f"{base}/tasks/execution-history", headers=h["viewer_a"])
    assert r.status_code == 200 and r.json()["count"] >= 2 and set(r.json()) == {"items", "count", "limit"}
    r = client.post(f"{base}/tasks/start-bulk", json={"task_ids": [t3, t4]}, headers=h["manager_a"])
    assert r.status_code == 200 and r.json()["count"] == 2
    assert client.post(f"{base}/tasks/start-bulk", json={"task_ids": [999999]}, headers=h["manager_a"]).json()["detail"]["task_ids"] == [999999]
    r = client.post(f"{base}/tasks/execute-bulk", json={"task_ids": [t3]}, headers=h["operator_a"])
    # Phase 1 containment (by design): external model execution is disabled whatever the settings are -> problem 503
    assert r.status_code == 503 and r.json()["detail"]["code"] == "external_ai_disabled", r.text
    # dashboard / briefing / workflow (every role)
    for who in ("owner_a", "viewer_a"):
        r = client.get(f"{base}/dashboard", headers=h[who])
        assert r.status_code == 200 and r.json()["tasks_total"] == 5 and "finance_by_currency" in r.json()
        assert client.get(f"{base}/ai-ceo/briefing", headers=h[who]).json()["business_overview"]["tasks_total"] == 5
        assert client.get(f"{base}/workflow/overview", headers=h[who]).json()["workflow"] == "task_lifecycle"
        assert client.get(f"{base}/workflow/overdue", headers=h[who]).json()["count"] == 0
    # AI-CEO plan: preview (operator), approve once per request id (admin), replay, conflict
    r = client.post(f"{base}/ai-ceo/plans/preview", json={"goal": "grow the revenue"}, headers=h["operator_a"])
    assert r.status_code == 200 and r.json()["safety"] == {"read_only": True, "tasks_created": 0, "actions_executed": 0}
    body = {"request_id": "req-plan-0001", "goal": "grow the revenue", "tasks": [{"title": "Plan A"}, {"title": "Plan B"}]}
    r = client.post(f"{base}/ai-ceo/plans/approve", json=body, headers=h["admin_a"])
    assert r.status_code == 200 and r.json()["created_count"] == 2 and r.json()["idempotent_replay"] is False
    r = client.post(f"{base}/ai-ceo/plans/approve", json=body, headers=h["admin_a"])
    assert r.status_code == 200 and r.json()["idempotent_replay"] is True and r.json()["created_count"] == 2
    r = client.post(f"{base}/ai-ceo/plans/approve", json={**body, "tasks": [{"title": "Other"}]}, headers=h["admin_a"])
    assert r.status_code == 409
    r = client.post(f"{base}/planning/generate", json={"goal": "plan something big"}, headers=h["manager_a"])
    assert r.status_code == 200 and r.json()["source"] == "local_fallback" and len(r.json()["tasks"]) == 4
    # agent routes: assignment, queue, assigned execution (idempotent), history, legacy history, legacy run
    agent = mk_agent(Session, a, ["task.read", "task.execute_internal", "plan.generate", "task.create"])
    t5 = mk_approved(client, a, h["owner_a"], h["admin_a"], "Exec task", action_directive="ACTION: create_project\nNAME: Proj X")
    r = client.post(f"{base}/ai-ceo/agents/assign-tasks", json={"agent_id": agent, "task_ids": [t5]}, headers=h["operator_a"])
    assert r.status_code == 200 and r.json()["assigned_count"] == 1 and r.json()["execution_started"] is False
    r = client.get(f"{base}/ai-ceo/agents/task-queue", headers=h["viewer_a"])
    assert r.status_code == 200 and r.json()["total"] == 1 and r.json()["execution_started"] is False
    ex = {"request_id": "req-exec-0001", "task_ids": [t5]}
    r = client.post(f"{base}/ai-ceo/agents/{agent}/execute-assigned-tasks", json=ex, headers=h["operator_a"])
    assert r.status_code == 200 and r.json()["status"] == "completed" and r.json()["idempotent_replay"] is False, r.text
    r = client.post(f"{base}/ai-ceo/agents/{agent}/execute-assigned-tasks", json=ex, headers=h["operator_a"])
    assert r.status_code == 200 and r.json()["idempotent_replay"] is True
    r = client.get(f"{base}/ai-ceo/agents/executions", headers=h["operator_a"])
    assert r.status_code == 200 and r.json()["total"] == 1 and r.json()["items"][0]["status"] == "completed"
    r = client.get(f"{base}/agent-executions", headers=h["manager_a"])
    assert r.status_code == 200 and r.json()["total"] == 1 and set(r.json()["items"][0]) == {
        "id", "agent_id", "requested_by", "goal", "status", "result", "error_message", "created_at", "finished_at"}
    r = client.post(f"{base}/agents/{agent}/run", json={"goal": "make a plan please"}, headers=h["operator_a"])
    assert r.status_code == 200 and r.json()["status"] == "completed" and len(r.json()["created_tasks"]) == 4
    assert client.get(f"{base}/agent-executions", headers=h["manager_a"]).json()["total"] == 2
    # unauthenticated: still 401
    assert client.get(f"{base}/tasks").status_code == 401


# ----------------------------------------------------------------------------- (b) each role keeps exactly its access
def test_every_role_gets_exactly_the_access_it_had_before(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    t = mk_task(client, a, h["owner_a"], "Probe task")["id"]
    table = route_table(a, t, 999999)
    assert len(table) == 34
    denied_total = 0
    for name, method, url, body, allowed in table:
        for role in ALL:
            r = call(client, method, url, h[ROLE_HEADER[role]], body)
            if role in allowed:
                assert r.status_code != 403, (name, role, r.status_code, r.text)
                assert r.status_code != 404 or r.json().get("detail") != NOT_FOUND, (name, role)
            else:
                denied_total += 1
                assert r.status_code == 403 and r.json() == {"detail": DENIED}, (name, role, r.status_code, r.text)
    # denials happen before any handler runs: the probe task is untouched and no task was created by a denied caller
    got = client.get(f"{C.format(c=a)}/tasks/execution-history", headers=h["owner_a"]).status_code
    assert got == 200
    probe = [x for x in client.get(f"{C.format(c=a)}/tasks?limit=100", headers=h["owner_a"]).json()["items"] if x["id"] == t][0]
    assert probe["status"] == "pending" and probe["title"] in ("Probe task", "Renamed by matrix")
    # each denial is chained in the tenant audit chain (authz.deny)
    assert audit_actions(Session, a).count("authz.deny") == denied_total > 0


def test_permissions_in_iam_policy():
    for role in OAM:
        assert {"tasks.read", "tasks.create", "tasks.update", "tasks.approve", "tasks.manage"} <= set(effective_permissions(role))
    for role in ("operator", "viewer"):
        assert "tasks.manage" not in effective_permissions(role) and "tasks.approve" not in effective_permissions(role)
    assert {"tasks.create", "tasks.update"} <= set(effective_permissions("operator"))
    assert not {"tasks.create", "tasks.update"} & set(effective_permissions("viewer"))
    # tasks.delete (the /api/v1 gate) stays owner/admin only; the legacy delete gate (+manager) is tasks.manage
    assert "tasks.delete" not in effective_permissions("manager") and "tasks.manage" in effective_permissions("manager")
    assert effective_permissions("custom-role") == ()


# ----------------------------------------------------------------------------- (c) cross-tenant isolation
def test_cross_tenant_access_is_404_and_returns_zero_rows(sw):
    client, ids, h, Session = sw
    a, b = ids["a"], ids["b"]
    ta = mk_approved(client, a, h["owner_a"], h["admin_a"], "A secret", action_directive="ACTION: create_customer\nNAME: A Customer")
    assert client.post(f"{C.format(c=a)}/tasks/{ta}/comments", json={"body": "A private note"}, headers=h["owner_a"]).status_code == 200
    agent_a = mk_agent(Session, a, ["task.read", "task.execute_internal"], "agent_a")
    assert client.post(f"{C.format(c=a)}/ai-ceo/agents/assign-tasks", json={"agent_id": agent_a, "task_ids": [ta]}, headers=h["owner_a"]).status_code == 200
    assert client.post(f"{C.format(c=a)}/ai-ceo/agents/{agent_a}/execute-assigned-tasks",
                       json={"request_id": "req-a-exec-01", "task_ids": [ta]}, headers=h["owner_a"]).status_code == 200
    assert client.post(f"{C.format(c=a)}/ai-ceo/plans/approve", json={"request_id": "req-a-plan-01", "goal": "goal of A", "tasks": [{"title": "A plan"}]},
                       headers=h["owner_a"]).status_code == 200
    tb = mk_task(client, b, h["owner_b"], "B task")["id"]
    # B's owner is not a member of A: every route answers 404 (existence not disclosed) with the legacy body
    for name, method, url, body, _ in route_table(a, ta, ta):
        r = call(client, method, url, h["owner_b"], body)
        assert r.status_code == 404 and r.json() == {"detail": NOT_FOUND}, (name, r.status_code, r.text)
    # a member of A cannot reach B either
    assert client.get(f"{C.format(c=b)}/tasks", headers=h["manager_a"]).status_code == 404
    # B's own company id with A's ids: the task/agent does not exist there, never A's rows
    bb = C.format(c=b)
    for method, url, body in [("patch", f"{bb}/tasks/{ta}", {"title": "hijack"}), ("delete", f"{bb}/tasks/{ta}", None),
                              ("post", f"{bb}/tasks/{ta}/approve", None), ("post", f"{bb}/tasks/{ta}/start", None),
                              ("post", f"{bb}/tasks/{ta}/status", {"status": "in_progress"}),
                              ("post", f"{bb}/tasks/{ta}/complete-after-review", None),
                              ("get", f"{bb}/tasks/{ta}/comments", None), ("post", f"{bb}/tasks/{ta}/comments", {"body": "planted"})]:
        r = call(client, method, url, h["owner_b"], body)
        assert r.status_code == 404 and r.json() == {"detail": TASK_NOT_FOUND}, (method, url, r.text)
    for url, body in [("tasks/preview-routing", {"task_ids": [ta]}), ("tasks/preview-internal-actions", {"task_ids": [ta]}),
                      ("tasks/run-internal-actions", {"task_ids": [ta]}), ("tasks/run-internal-reports", {"task_ids": [ta]}),
                      ("tasks/export-bulk", {"task_ids": [ta]}), ("tasks/start-bulk", {"task_ids": [ta]})]:
        r = client.post(f"{bb}/{url}", json=body, headers=h["owner_b"])
        assert r.status_code == 404 and r.json()["detail"]["task_ids"] == [ta], (url, r.text)
    r = client.post(f"{bb}/tasks/lifecycle-summary", json={"task_ids": [ta]}, headers=h["owner_b"])
    assert r.status_code == 200 and r.json()["items"] == [{"task_id": ta, "found": False, "message": "المهمة غير موجودة ضمن الشركة الحالية"}]
    r = client.post(f"{bb}/ai-ceo/agents/assign-tasks", json={"agent_id": agent_a, "task_ids": [tb]}, headers=h["owner_b"])
    assert r.status_code == 404
    r = client.post(f"{bb}/ai-ceo/agents/{agent_a}/execute-assigned-tasks", json={"request_id": "req-evil-0001", "task_ids": [tb]}, headers=h["owner_b"])
    assert r.status_code == 404
    assert client.post(f"{bb}/agents/{agent_a}/run", json={"goal": "make a plan please"}, headers=h["owner_b"]).status_code == 404
    # B's plan approval with A's request id is a fresh request in B (zero rows of A are visible), and does not replay A's
    r = client.post(f"{bb}/ai-ceo/plans/approve", json={"request_id": "req-a-plan-01", "goal": "goal of A", "tasks": [{"title": "A plan"}]}, headers=h["owner_b"])
    assert r.status_code == 200 and r.json()["idempotent_replay"] is False
    # lists show only own rows; zero rows of A in B's views
    assert [x["title"] for x in client.get(f"{bb}/tasks", headers=h["owner_b"]).json()["items"]] == ["A plan", "B task"]
    assert client.get(f"{bb}/agent-executions", headers=h["owner_b"]).json()["items"] == []
    assert client.get(f"{bb}/ai-ceo/agents/executions", headers=h["owner_b"]).json()["items"] == []
    assert client.get(f"{bb}/ai-ceo/agents/task-queue", headers=h["owner_b"]).json()["total"] == 0
    assert client.get(f"{bb}/tasks/{tb}/comments", headers=h["owner_b"]).json() == []
    assert client.get(f"{bb}/dashboard", headers=h["owner_b"]).json()["tasks_total"] == 2
    assert client.get(f"{bb}/tasks/execution-history", headers=h["owner_b"]).json()["items"] == []
    # A's data is untouched
    ba = C.format(c=a)
    assert [x["title"] for x in client.get(f"{ba}/tasks?search=secret", headers=h["owner_a"]).json()["items"]] == ["A secret"]
    assert [c["body"] for c in client.get(f"{ba}/tasks/{ta}/comments", headers=h["owner_a"]).json()][0] == "A private note"
    assert client.get(f"{ba}/agent-executions", headers=h["owner_a"]).json()["total"] == 1
    # no authz event was written into the chain of the organization the outsider probed
    assert "authz.deny" not in audit_actions(Session, a)
    assert len(client.get(f"{ba}/audit", headers=h["owner_a"]).json()["items"]) > 0


# ----------------------------------------------------------------------------- (d) PostgreSQL, NOBYPASSRLS role
def _seed_tenant(client, Session, org, owner, approver, tag):
    """Populate tasks + all three new tables for one tenant through the real HTTP API; returns (task_id, agent_id)."""
    base = C.format(c=org)
    t = mk_approved(client, org, owner, approver, f"Task {tag}", action_directive=f"ACTION: create_customer\nNAME: Cust {tag}")
    assert client.post(f"{base}/tasks/{t}/comments", json={"body": f"comment {tag}"}, headers=owner).status_code == 200
    agent = mk_agent(Session, org, ["task.read", "task.execute_internal", "plan.generate", "task.create"], f"agent_{tag}")
    assert client.post(f"{base}/ai-ceo/agents/assign-tasks", json={"agent_id": agent, "task_ids": [t]}, headers=owner).status_code == 200
    r = client.post(f"{base}/ai-ceo/agents/{agent}/execute-assigned-tasks", json={"request_id": f"req-{tag}-exec01", "task_ids": [t]}, headers=owner)
    assert r.status_code == 200 and r.json()["status"] == "completed", r.text
    r = client.post(f"{base}/ai-ceo/plans/approve", json={"request_id": f"req-{tag}-plan01", "goal": f"goal {tag}", "tasks": [{"title": f"Plan {tag}"}]}, headers=owner)
    assert r.status_code == 200
    r = client.post(f"{base}/agents/{agent}/run", json={"goal": "make a plan please"}, headers=owner)
    assert r.status_code == 200
    return t, agent


def test_pg_tasks_routes_as_nosuperuser_role_and_db_enforced_isolation(sw_role):
    client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role, set_config_calls = sw_role
    a, b = ids["a"], ids["b"]
    with app_engine.connect() as c:
        assert c.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one() == (False, False)
        assert rls_role_problems(c) == []
        assert set(NEW_TABLES) <= set(RLS_PROTECTED_TABLES) and "tasks" in RLS_PROTECTED_TABLES
        assert rls_policy_problems(c) == []
    assert enforce_rls_role(app_engine, "production") == []

    # --- every route family works for both tenants through the app role (inserts pass WITH CHECK) -------------------
    ta, agent_a = _seed_tenant(client, OwnerSession, a, h["owner_a"], h["admin_a"], "a")
    tb, agent_b = _seed_tenant(client, OwnerSession, b, h["owner_b"], h["owner_b"], "b")   # B: sole owner may self-approve
    ba, bb = C.format(c=a), C.format(c=b)
    for who, base, tid in (("owner_a", ba, ta), ("owner_b", bb, tb)):
        assert client.get(f"{base}/tasks/{tid}/comments", headers=h[who]).status_code == 200
        assert client.get(f"{base}/agent-executions", headers=h[who]).json()["total"] == 2
        assert client.get(f"{base}/ai-ceo/agents/executions", headers=h[who]).json()["total"] == 2
        assert client.post(f"{base}/tasks/export-bulk", json={"task_ids": [tid]}, headers=h[who]).status_code == 200
        assert client.get(f"{base}/dashboard", headers=h[who]).status_code == 200
    # authorization and cross-tenant behaviour hold under the role as well
    assert client.post(f"{ba}/tasks", json={"title": "nope nope"}, headers=h["viewer_a"]).status_code == 403
    assert client.get(f"{ba}/tasks", headers=h["owner_b"]).status_code == 404
    assert client.get(f"{bb}/tasks/{ta}/comments", headers=h["owner_b"]).status_code == 404
    # Phase 1 (by design): tasks own an immutable journey, so DELETE is refused (409 task_has_history); the task and its
    # comments stay (previously the delete cascaded to the comments)
    doomed = mk_task(client, b, h["owner_b"], "Doomed task")["id"]
    assert client.post(f"{bb}/tasks/{doomed}/comments", json={"body": "to be cascaded"}, headers=h["owner_b"]).status_code == 200
    owner = OwnerSession()
    assert owner.execute(text("SELECT count(*) FROM task_comments WHERE task_id = :t"), {"t": doomed}).scalar() == 1
    owner.close()
    r = client.delete(f"{bb}/tasks/{doomed}", headers=h["owner_b"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "task_has_history", r.text
    owner = OwnerSession()
    assert owner.execute(text("SELECT count(*) FROM task_comments WHERE task_id = :t"), {"t": doomed}).scalar() == 1
    owner.close()
    # the request sessions really set the org context for the tenant they serve
    assert {str(a), str(b)} <= set(set_config_calls)

    # --- the DATABASE blocks cross-tenant access with the application filter removed ------------------------------
    owner = OwnerSession()
    for table in NEW_TABLES + ("tasks",):
        assert owner.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :o"), {"o": b}).scalar() > 0, table
        assert owner.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :o"), {"o": a}).scalar() > 0, table
    b_task = owner.execute(text("SELECT id FROM tasks WHERE company_id = :o LIMIT 1"), {"o": b}).scalar()
    b_agent = agent_b
    b_user = owner.execute(text("SELECT user_id FROM memberships WHERE company_id = :o LIMIT 1"), {"o": b}).scalar()
    owner.close()
    db = AppSession()
    set_rls_org(db, a)                       # request scoped to A, "forgot" the company filter
    for table in NEW_TABLES + ("tasks",):
        assert db.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :o"), {"o": b}).scalar() == 0, table
        total = db.execute(text(f"SELECT count(*) FROM {table}")).scalar()
        assert total == db.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :o"), {"o": a}).scalar() > 0, table
    # cross-tenant UPDATE / DELETE touch nothing, own-tenant UPDATE works
    assert db.execute(text("UPDATE task_comments SET body = 'hijack' WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("UPDATE agent_executions SET status = 'failed' WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("UPDATE ai_ceo_plan_approvals SET goal = 'hijack' WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("UPDATE tasks SET title = 'hijack' WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("DELETE FROM task_comments WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("DELETE FROM agent_executions WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("DELETE FROM ai_ceo_plan_approvals WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("UPDATE task_comments SET body = 'mine' WHERE company_id = :o"), {"o": a}).rowcount > 0
    assert db.execute(text("UPDATE agent_executions SET error_message = 'mine' WHERE company_id = :o"), {"o": a}).rowcount > 0
    assert db.execute(text("UPDATE ai_ceo_plan_approvals SET goal = goal WHERE company_id = :o"), {"o": a}).rowcount > 0
    db.rollback()
    # cross-tenant INSERT is rejected by the policy (WITH CHECK), for each new table
    inserts = {
        "task_comments": ("INSERT INTO task_comments (company_id, task_id, user_id, body, created_at) "
                          "VALUES (:b, :t, :u, 'planted', now())", {"b": b, "t": b_task, "u": b_user}),
        "agent_executions": ("INSERT INTO agent_executions (company_id, agent_id, requested_by, goal, status, result_json, error_message, created_at) "
                             "VALUES (:b, :ag, :u, 'planted', 'queued', '{}', '', now())", {"b": b, "ag": b_agent, "u": b_user}),
        "ai_ceo_plan_approvals": ("INSERT INTO ai_ceo_plan_approvals (company_id, request_id, approved_by, goal, result_json, created_at) "
                                  "VALUES (:b, 'req-planted-001', :u, 'planted', '{}', now())", {"b": b, "u": b_user}),
    }
    for table, (sql, params) in inserts.items():
        set_rls_org(db, a)
        with pytest.raises(DBAPIError, match="row-level security"):
            db.execute(text(sql), params)
        db.rollback()
    db.close()
    owner = OwnerSession()
    assert owner.execute(text("SELECT count(*) FROM task_comments WHERE body IN ('hijack','planted')")).scalar() == 0
    assert owner.execute(text("SELECT count(*) FROM agent_executions WHERE goal = 'planted' OR status = 'failed'")).scalar() == 0
    assert owner.execute(text("SELECT count(*) FROM ai_ceo_plan_approvals WHERE goal IN ('hijack','planted')")).scalar() == 0
    owner.close()
    # an unscoped session is STRICT since 0041 (no rows); only the explicit system scope (overdue sweep / worker) sees all
    from app.rls_system import system_scope
    db = AppSession()
    for table in NEW_TABLES:
        assert db.execute(text(f"SELECT count(DISTINCT company_id) FROM {table}")).scalar() == 0, table
    db.rollback()
    with system_scope(db, "system_test"):
        for table in NEW_TABLES:
            assert db.execute(text(f"SELECT count(DISTINCT company_id) FROM {table}")).scalar() == 2, table
    db.rollback(); db.close()


def test_pg_migration_0033_policies_present(sw):
    client, ids, h, Session = sw
    engine = Session.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL (TEST_DATABASE_URL)")
    with engine.connect() as c:
        rows = {r[0]: (r[1], r[2]) for r in c.execute(text(
            "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = ANY(:t)"), {"t": list(NEW_TABLES)})}
        pols = {r[0]: (r[1], r[2]) for r in c.execute(text(
            "SELECT tablename, qual, with_check FROM pg_policies WHERE policyname = 'tenant_isolation' AND tablename = ANY(:t)"), {"t": list(NEW_TABLES)})}
    assert rows == {t: (True, True) for t in NEW_TABLES} and set(pols) == set(NEW_TABLES)
    for qual, check in pols.values():           # same predicate on every table (0041: strict, unset org = no rows)
        assert "app.current_org_id" in qual and "company_id" in qual and qual == check
