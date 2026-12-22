"""Phase 1: governed task operations on the canonical v1 API (approve / reject / cancel / reopen / events).

Runs on SQLite and, with TEST_DATABASE_URL, on PostgreSQL (`sw` fixture: users owner_a/admin_a/manager_a/operator_a/
viewer_a in tenant A, owner_b in tenant B).
"""
import json

import pytest
from sqlalchemy import select

from app import task_lifecycle
from app.models import OutboxEvent, Task, TaskEvent
from tests.test_enterprise_core import env  # noqa: F401  (fixture used by sw)
from tests.test_legacy_software_rls_increment7 import sw  # noqa: F401  (fixture)
from tests.test_legacy_software_rls_increment7 import audit_actions

V1 = "/api/v1/organizations/{o}/tasks"


def mk(client, org, hdrs, key, title="Governed task"):
    r = client.post(V1.format(o=org), json={"title": title}, headers={**hdrs, "Idempotency-Key": key})
    assert r.status_code == 201, r.text
    return r.json()


def op(client, org, tid, name, hdrs, body=None, key=None):
    h = {**hdrs, **({"Idempotency-Key": key} if key else {})}
    return client.post(f"{V1.format(o=org)}/{tid}/{name}", json=body, headers=h)


def events(Session, tid):
    db = Session()
    try:
        return [(e.seq, e.operation, e.from_state, e.to_state) for e in
                db.execute(select(TaskEvent).where(TaskEvent.task_id == tid).order_by(TaskEvent.seq)).scalars()]
    finally:
        db.close()


def outbox_types(Session, org):
    db = Session()
    try:
        return [e.event_type for e in db.execute(select(OutboxEvent).where(OutboxEvent.organization_id == org)
                                                 .order_by(OutboxEvent.created_at)).scalars()]
    finally:
        db.close()


def test_create_records_journey_and_events_route(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    t = mk(client, a, h["admin_a"], "k-create-0001")
    assert t["status"] == "pending" and t["journey_state"] == "CREATED"
    assert events(Session, t["id"]) == [(1, "created", None, "CREATED")]
    r = client.get(f"{V1.format(o=a)}/{t['id']}/events", headers=h["viewer_a"])
    assert r.status_code == 200 and [e["operation"] for e in r.json()["items"]] == ["created"]
    assert r.json()["items"][0]["actor_user_id"] is not None and r.json()["items"][0]["details"] == {"source": "api_v1"}
    assert client.get(f"{V1.format(o=ids['b'])}/{t['id']}/events", headers=h["owner_b"]).status_code == 404


def test_approve_start_complete_flow_persists_event_audit_and_outbox(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    t = mk(client, a, h["admin_a"], "k-flow-00001")
    r = op(client, a, t["id"], "approve", h["owner_a"], {"reason": "looks good"})
    assert r.status_code == 200 and (r.json()["status"], r.json()["journey_state"]) == ("approved", "APPROVED")
    r = op(client, a, t["id"], "start", h["admin_a"])
    assert r.status_code == 200 and (r.json()["status"], r.json()["journey_state"]) == ("in_progress", "EXECUTING")
    r = op(client, a, t["id"], "complete", h["admin_a"])
    assert r.status_code == 200 and (r.json()["status"], r.json()["journey_state"]) == ("completed", "COMPLETED")
    assert events(Session, t["id"]) == [(1, "created", None, "CREATED"), (2, "approved", "CREATED", "APPROVED"),
                                        (3, "started", "APPROVED", "EXECUTING"), (4, "completed", "EXECUTING", "COMPLETED")]
    types = outbox_types(Session, a)
    assert {"aurora.task.created.v1", "aurora.task.approved.v1", "aurora.task.started.v1",
            "aurora.task.completed.v1"} <= set(types)
    acts = audit_actions(Session, a)       # chained audit; pre-Phase-1 action names are preserved for start/complete
    assert {"task.created", "task.approved", "task.in_progress", "task.completed"} <= set(acts)
    ev = client.get(f"{V1.format(o=a)}/{t['id']}/events", headers=h["viewer_a"]).json()["items"]
    assert ev[1]["reason"] == "looks good" and ev[1]["from_status"] == "pending" and ev[1]["to_status"] == "approved"


@pytest.mark.parametrize("name", ["approve", "reject", "cancel", "reopen"])
@pytest.mark.parametrize("who", ["viewer_a", "operator_a"])
def test_governed_operations_denied_for_unprivileged_roles(sw, name, who):
    client, ids, h, Session = sw
    t = mk(client, ids["a"], h["admin_a"], f"k-deny-{name}-{who}"[:40])
    r = op(client, ids["a"], t["id"], name, h[who], {"reason": "because"})
    assert r.status_code == 403 and r.json()["code"] == "permission_denied"
    assert events(Session, t["id"]) == [(1, "created", None, "CREATED")]


def test_manager_can_approve_and_self_review_is_forbidden(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    t = mk(client, a, h["admin_a"], "k-self-00001")
    r = op(client, a, t["id"], "approve", h["admin_a"])          # creator reviewing their own task
    assert r.status_code == 403 and r.json()["code"] == "self_review_forbidden"
    r = op(client, a, t["id"], "reject", h["admin_a"], {"reason": "no"})
    assert r.status_code == 403 and r.json()["code"] == "self_review_forbidden"
    assert op(client, a, t["id"], "approve", h["manager_a"]).status_code == 200
    assert events(Session, t["id"])[-1] == (2, "approved", "CREATED", "APPROVED")


def test_reject_requires_reason_and_rejected_task_is_closed(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    t = mk(client, a, h["admin_a"], "k-reject-0001")
    r = op(client, a, t["id"], "reject", h["manager_a"], {"reason": "  "})
    assert r.status_code == 422 and r.json()["code"] == "reason_required"
    assert op(client, a, t["id"], "reject", h["manager_a"]).status_code == 422          # no body at all
    r = op(client, a, t["id"], "reject", h["manager_a"], {"reason": "out of scope"})
    assert r.status_code == 200 and (r.json()["status"], r.json()["journey_state"]) == ("rejected", "REJECTED")
    # a rejected task cannot be approved/started/cancelled (409 from the single state machine)
    for name in ("approve", "start", "complete"):
        r = op(client, a, t["id"], name, h["owner_a"])
        assert r.status_code == 409, (name, r.text)
    r = op(client, a, t["id"], "cancel", h["owner_a"], {"reason": "x"})
    assert r.status_code == 409 and r.json()["code"] == "invalid_task_transition"
    # an ordinary edit through the legacy PATCH never reopens it
    r = client.patch(f"/api/companies/{a}/tasks/{t['id']}", json={"title": "edited after reject"}, headers=h["owner_a"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "task_reopen_required"
    got = client.get(f"{V1.format(o=a)}/{t['id']}", headers=h["viewer_a"]).json()
    assert (got["status"], got["journey_state"], got["title"]) == ("rejected", "REJECTED", "Governed task")


def test_reopen_is_the_only_way_back_and_needs_reason_and_manage(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    t = mk(client, a, h["admin_a"], "k-reopen-001")
    assert op(client, a, t["id"], "reopen", h["owner_a"], {"reason": "too early"}).status_code == 409   # not closed
    op(client, a, t["id"], "reject", h["manager_a"], {"reason": "nope"})
    assert op(client, a, t["id"], "reopen", h["owner_a"]).status_code == 422                          # reason required
    r = op(client, a, t["id"], "reopen", h["owner_a"], {"reason": "new information"})
    assert r.status_code == 200 and (r.json()["status"], r.json()["journey_state"]) == ("pending", "CREATED")
    assert [e[1] for e in events(Session, t["id"])] == ["created", "rejected", "reopened"]
    assert "aurora.task.reopened.v1" in outbox_types(Session, a) and "task.reopened" in audit_actions(Session, a)
    assert op(client, a, t["id"], "approve", h["manager_a"]).status_code == 200                        # governed again


def test_cancel_requires_reason_and_completed_is_final(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    t = mk(client, a, h["admin_a"], "k-cancel-001")
    assert op(client, a, t["id"], "cancel", h["owner_a"]).status_code == 422
    r = op(client, a, t["id"], "cancel", h["owner_a"], {"reason": "obsolete"})
    assert r.status_code == 200 and r.json()["journey_state"] == "CANCELLED" and r.json()["status"] == "rejected"
    assert "aurora.task.cancelled.v1" in outbox_types(Session, a)
    t2 = mk(client, a, h["admin_a"], "k-cancel-002")
    for name in ("approve", "start", "complete"):
        assert op(client, a, t2["id"], name, h["manager_a"] if name == "approve" else h["admin_a"]).status_code == 200
    r = op(client, a, t2["id"], "cancel", h["owner_a"], {"reason": "late"})
    assert r.status_code == 409 and r.json()["code"] == "invalid_task_transition"


def test_duplicate_without_key_is_409_and_with_key_is_replayed_once(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    t = mk(client, a, h["admin_a"], "k-dup-0000001")
    assert op(client, a, t["id"], "approve", h["manager_a"]).status_code == 200
    r = op(client, a, t["id"], "approve", h["manager_a"])                       # duplicate, no key: state machine 409
    assert r.status_code == 409 and r.json()["code"] == "invalid_task_transition"
    t2 = mk(client, a, h["admin_a"], "k-dup-0000002")
    r1 = op(client, a, t2["id"], "approve", h["manager_a"], key="appr-key-0000001")
    r2 = op(client, a, t2["id"], "approve", h["manager_a"], key="appr-key-0000001")
    assert r1.status_code == r2.status_code == 200 and r2.headers.get("Idempotent-Replay") == "true"
    assert r1.json() == r2.json()
    assert [e[1] for e in events(Session, t2["id"])] == ["created", "approved"]          # applied exactly once
    assert outbox_types(Session, a).count("aurora.task.approved.v1") == 2                # t and t2, one each
    # same key, different payload -> 422 ; malformed key -> 400
    r = op(client, a, t2["id"], "approve", h["manager_a"], {"reason": "different"}, key="appr-key-0000001")
    assert r.status_code == 422 and r.json()["code"] == "idempotency_key_reuse"
    assert op(client, a, t2["id"], "approve", h["manager_a"], key="bad key").status_code == 400


def test_cross_tenant_governed_operations_are_404(sw):
    client, ids, h, Session = sw
    a, b = ids["a"], ids["b"]
    t = mk(client, a, h["admin_a"], "k-xtenant-01")
    for name in ("approve", "reject", "cancel", "reopen"):
        # B's owner on A's URL: the organization does not exist for them
        assert op(client, a, t["id"], name, h["owner_b"], {"reason": "r"}).status_code == 404, name
        # B's owner on B's URL with A's task id: the task does not exist in B
        r = op(client, b, t["id"], name, h["owner_b"], {"reason": "r"})
        assert r.status_code == 404 and r.json()["code"] == "task_not_found", name
    assert events(Session, t["id"]) == [(1, "created", None, "CREATED")]


def test_failed_transition_rolls_back_every_side_effect(sw, monkeypatch):
    client, ids, h, Session = sw
    a = ids["a"]
    t = mk(client, a, h["admin_a"], "k-rollback-01")
    before_audit = len(audit_actions(Session, a))

    def boom(*args, **kwargs):
        raise RuntimeError("outbox down")
    monkeypatch.setattr(task_lifecycle, "enqueue_outbox_event", boom)
    with pytest.raises(RuntimeError):
        client.post(f"{V1.format(o=a)}/{t['id']}/approve", headers=h["manager_a"])
    monkeypatch.undo()
    db = Session()
    row = db.get(Task, t["id"])
    assert (row.status, row.journey_state) == ("pending", "CREATED")
    db.close()
    assert events(Session, t["id"]) == [(1, "created", None, "CREATED")]            # no partial task_events row
    assert "task.approved" not in audit_actions(Session, a)[before_audit:]           # no partial chained audit
    assert op(client, a, t["id"], "approve", h["manager_a"]).status_code == 200      # and the task is still approvable
