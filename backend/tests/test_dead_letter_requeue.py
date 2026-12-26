"""Authorized, audited requeue of dead-lettered outbox events (Phase 6 increment 3): platform-operator only (deny + record), mandatory
reason, Idempotency-Key required, metadata-only listing with an opaque cursor, the relay retries the event and releases its held
aggregate. SQLite; no network."""
import pytest
from sqlalchemy import select, update

from app.config import settings
from app.enterprise_core import RELAY_MAX_ATTEMPTS, relay_outbox_events_once
from app.models import OutboxEvent, OutboxRequeueEvent, User, now_utc
from tests.event_helpers import FakeStreamRedis, make_event
from tests.test_enterprise_core import env  # noqa: F401  (fixture; the PostgreSQL parameter is deselected by -k "not postgres")

BASE = "/api/v1/platform/outbox/dead-letters"
KEY = {"Idempotency-Key": "requeue-key-0001"}
REASON = "redis stream was repaired after the incident"


@pytest.fixture
def mp(monkeypatch):
    return monkeypatch


def uid(Session, name):
    db = Session()
    try:
        return db.execute(select(User.id).where(User.email == f"{name}@t.local")).scalar_one()
    finally:
        db.close()


def make_operator(mp, Session, name="manager_a"):
    mp.setattr(settings, "aurora_platform_operator_user_ids", str(uid(Session, name)))


def dead_letter(Session, org, n=1, aggregate_id=1):
    db = Session()
    rows = [make_event(db, org, aggregate_id=aggregate_id, op=op, seq=i + 1)
            for i, op in enumerate(("started", "completed", "approved")[:n])]
    db.execute(update(OutboxEvent).where(OutboxEvent.id == rows[0].id).values(
        dead_lettered_at=now_utc(), attempts=RELAY_MAX_ATTEMPTS, last_error="ValueError"))
    db.commit()
    ids = [r.id for r in rows]
    db.close()
    return ids


def events(Session):
    db = Session()
    try:
        return db.execute(select(OutboxRequeueEvent).order_by(OutboxRequeueEvent.id)).scalars().all()
    finally:
        db.close()


def tenant_audit(client, h, org, who="owner_a"):
    r = client.get(f"/api/v1/organizations/{org}/audit-events", params={"action": "outbox.requeue.*", "limit": 200}, headers=h[who])
    assert r.status_code == 200, r.text
    return r.json()["items"]


def test_non_operator_is_denied_and_the_attempt_is_recorded(env, mp):
    client, ids, h, Session = env
    mp.setattr(settings, "aurora_platform_operator_user_ids", "")
    (eid,) = dead_letter(Session, ids["a"])
    for who in ("owner_a", "admin_a", "viewer_a", "owner_b"):                      # tenant roles grant nothing
        r = client.post(f"{BASE}/{eid}/requeue", json={"reason": REASON}, headers={**h[who], **KEY})
        assert r.status_code == 403 and r.json()["code"] == "platform_operator_required", who
        assert client.get(BASE, headers=h[who]).status_code == 403
    recs = events(Session)
    assert len(recs) == 4 and {e.outcome for e in recs} == {"denied"} and {e.actor_role for e in recs} == {"non_operator"}
    assert all(e.outbox_event_id == eid and e.organization_id == ids["a"] for e in recs)
    audit = tenant_audit(client, h, ids["a"])                                     # the denials are in the EVENT'S tenant chain
    assert [a["action"] for a in audit] == ["outbox.requeue.denied"] * 4
    assert {a["details"]["outcome"] for a in audit} == {"denied"} and {a["details"]["attempt_number"] for a in audit} == {0}
    assert tenant_audit(client, h, ids["b"], "owner_b") == []                     # never in another tenant's chain
    db = Session()
    row = db.get(OutboxEvent, eid)
    assert row.dead_lettered_at is not None and row.attempts == RELAY_MAX_ATTEMPTS         # nothing changed
    db.close()


def test_requeue_requires_idempotency_key_valid_reason_and_a_real_dead_letter(env, mp):
    client, ids, h, Session = env
    make_operator(mp, Session)
    (eid,) = dead_letter(Session, ids["a"])
    url, who = f"{BASE}/{eid}/requeue", h["manager_a"]
    r = client.post(url, json={"reason": REASON}, headers=who)
    assert r.status_code == 428 and r.json()["code"] == "idempotency_key_required"
    r = client.post(url, json={"reason": REASON}, headers={**who, "Idempotency-Key": "short"})
    assert r.status_code == 400 and r.json()["code"] == "idempotency_key_invalid"
    for body in ({}, {"reason": ""}, {"reason": "too short"}, {"reason": "x" * 501}, {"reason": REASON, "extra": 1}):
        assert client.post(url, json=body, headers={**who, **KEY}).status_code == 422, body
    assert client.post(f"{BASE}/not-a-uuid/requeue", json={"reason": REASON}, headers={**who, **KEY}).status_code == 422
    missing = "00000000-0000-4000-8000-000000000000"
    assert client.post(f"{BASE}/{missing}/requeue", json={"reason": REASON}, headers={**who, **KEY}).status_code == 404
    db = Session()
    live = make_event(db, ids["a"], aggregate_id=99).id
    db.close()
    r = client.post(f"{BASE}/{live}/requeue", json={"reason": REASON}, headers={**who, **KEY})
    assert r.status_code == 409 and r.json()["code"] == "not_dead_lettered"
    recs = events(Session)                                                         # 404 and 409 are recorded as failed, never applied
    assert [(e.outcome, e.organization_id) for e in recs] == [("failed", None), ("failed", ids["a"])]
    failed = tenant_audit(client, h, ids["a"])                                     # only the 409 knows its tenant
    assert [(a["action"], a["details"]["event_id"]) for a in failed] == [("outbox.requeue.failed", live)]
    db = Session()
    assert db.get(OutboxEvent, eid).dead_lettered_at is not None
    db.close()


def test_requeue_is_audited_idempotent_returns_no_payload_and_releases_the_held_aggregate(env, mp):
    client, ids, h, Session = env
    make_operator(mp, Session)
    e1, e2, e3 = dead_letter(Session, ids["a"], n=3)
    poison = FakeStreamRedis()
    db = Session()
    assert relay_outbox_events_once(db, poison) == 0                               # dead e1 holds e2 and e3
    assert poison.entries("aurora:events") == []
    who = h["manager_a"]
    r = client.post(f"{BASE}/{e1}/requeue", json={"reason": REASON}, headers={**who, **KEY})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["event_id"] == e1 and body["organization_id"] == ids["a"] and body["status"] == "requeued"
    assert body["previous_attempts"] == RELAY_MAX_ATTEMPTS and body["idempotent_replay"] is False
    assert "payload" not in body and "aurora.task" not in r.text
    (rec,) = events(Session)
    assert (rec.outcome, rec.actor_role, rec.actor_user_id, rec.reason) == ("applied", "platform_operator", uid(Session, "manager_a"), REASON)
    assert (rec.outbox_event_id, rec.organization_id, rec.previous_attempts, rec.previous_last_error, rec.idempotency_key) == \
        (e1, ids["a"], RELAY_MAX_ATTEMPTS, "ValueError", KEY["Idempotency-Key"])
    assert rec.correlation_id is not None and rec.created_at is not None
    db.expire_all()
    row = db.get(OutboxEvent, e1)
    assert row.dead_lettered_at is None and row.attempts == 0 and row.published_at is None
    (entry,) = tenant_audit(client, h, ids["a"])                                   # one tenant audit entry, same transaction
    d = entry["details"]
    assert entry["action"] == "outbox.requeue.requeued" and entry["actor_user_id"] == uid(Session, "manager_a")
    assert (d["event_id"], d["aggregate_type"], d["aggregate_id"], d["organization_id"], d["reason"], d["attempt_number"],
            d["outcome"]) == (e1, "task", "1", ids["a"], REASON, 1, "requeued")
    assert d["original_event"]["id"] == e1 and d["original_event"]["type"] == "aurora.task.started.v1" and "seq" in d["original_event"]
    assert "payload" not in d and "from_state" not in str(d) and d["occurred_at"]
    assert tenant_audit(client, h, ids["b"], "owner_b") == []
    # replay with the same key: same answer, no second record, no second state change
    again = client.post(f"{BASE}/{e1}/requeue", json={"reason": REASON}, headers={**who, **KEY})
    assert again.status_code == 200 and again.json() == {**body, "idempotent_replay": True}
    assert len(events(Session)) == 1 and len(tenant_audit(client, h, ids["a"])) == 1    # a replay writes no second audit entry
    # same key with a different payload is refused
    clash = client.post(f"{BASE}/{e1}/requeue", json={"reason": REASON + " (changed)"}, headers={**who, **KEY})
    assert clash.status_code == 422 and clash.json()["code"] == "idempotency_key_reuse"
    # the relay now publishes the whole aggregate, in order
    relayed = FakeStreamRedis()
    assert relay_outbox_events_once(db, relayed) == 3
    assert [f["event_id"] for _, f in relayed.entries("aurora:events")] == [e1, e2, e3]
    # requeueing something that is no longer dead-lettered is a conflict (a NEW key must not double-apply)
    r2 = client.post(f"{BASE}/{e1}/requeue", json={"reason": REASON}, headers={**who, "Idempotency-Key": "requeue-key-0002"})
    assert r2.status_code == 409
    db.close()


def test_listing_is_metadata_only_cursor_paged_and_platform_operator_only(env, mp):
    client, ids, h, Session = env
    make_operator(mp, Session)
    created = [dead_letter(Session, ids["a" if i % 2 == 0 else "b"], aggregate_id=100 + i)[0] for i in range(5)]
    who = h["manager_a"]
    seen, cursor, pages = [], None, 0
    while True:
        params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        r = client.get(BASE, params=params, headers=who)
        assert r.status_code == 200, r.text
        page = r.json()
        assert len(page["items"]) <= 2
        for item in page["items"]:
            assert set(item) == {"event_id", "organization_id", "event_type", "aggregate_type", "aggregate_id", "attempts",
                                 "last_error", "correlation_id", "created_at", "dead_lettered_at", "aggregate_seq", "held_behind"}   # no payload
        seen += [i["event_id"] for i in page["items"]]
        pages += 1
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert seen == created and pages == 3                                           # both tenants, oldest first, no duplicates
    assert page["dead_lettered_total"] == 5 and page["held_total"] == 0
    assert client.get(BASE, params={"cursor": "###"}, headers=who).status_code == 400
    assert client.get(BASE, params={"limit": 0}, headers=who).status_code == 422
    assert client.get(BASE, params={"limit": 101}, headers=who).status_code == 422
    assert client.get(BASE, headers=h["owner_a"]).status_code == 403


def test_requeues_are_audited_only_in_each_events_own_tenant(env, mp):
    client, ids, h, Session = env
    make_operator(mp, Session)
    (ea,) = dead_letter(Session, ids["a"], aggregate_id=1)
    (eb,) = dead_letter(Session, ids["b"], aggregate_id=1)
    for n, e in enumerate((ea, eb)):
        r = client.post(f"{BASE}/{e}/requeue", json={"reason": REASON}, headers={**h["manager_a"], "Idempotency-Key": f"tenant-key-000{n}"})
        assert r.status_code == 200, r.text
    a, b = tenant_audit(client, h, ids["a"]), tenant_audit(client, h, ids["b"], "owner_b")
    assert [x["details"]["event_id"] for x in a] == [ea] and [x["details"]["event_id"] for x in b] == [eb]
    assert all(x["organization_id"] == ids["a"] for x in a) and all(x["organization_id"] == ids["b"] for x in b)
    # a tenant user cannot read the other tenant's audit chain at all
    assert client.get(f"/api/v1/organizations/{ids['b']}/audit-events", headers=h["owner_a"]).status_code == 404
    # the second requeue of the SAME event (after it was dead-lettered again) is attempt number 2
    db = Session()
    db.execute(update(OutboxEvent).where(OutboxEvent.id == ea).values(dead_lettered_at=now_utc(), attempts=RELAY_MAX_ATTEMPTS))
    db.commit()
    db.close()
    assert client.post(f"{BASE}/{ea}/requeue", json={"reason": REASON}, headers={**h["manager_a"], "Idempotency-Key": "tenant-key-0009"}).status_code == 200
    assert [x["details"]["attempt_number"] for x in tenant_audit(client, h, ids["a"])] == [2, 1]      # newest first
