"""Additive read APIs: dashboard in-progress/completed counts, approvals status filter + summary, audit filters."""
from datetime import timedelta

from app.enterprise_core import set_rls_org, append_audit_event
from app.models import Task, User, now_utc
from tests.test_enterprise_core import BIND, env, post_approval  # noqa: F401  (env is a fixture)

ORG = "/api/v1/organizations/{}"


def _grant(client, org, hdrs, aid, body=BIND):
    return client.post(f"{ORG.format(org)}/approvals/{aid}/grant", json={**body, "reason": "ok"}, headers=hdrs)


def _seed_approvals(client, ids, h):
    """Org A: 2 pending + 1 granted + 1 rejected; org B: 1 pending."""
    ids_ = []
    for i in range(4):
        body = {**BIND, "target_id": f"rel-{i}"}
        r = post_approval(client, ids["a"], h["admin_a"], key=f"key-a-{i:07d}", body=body)
        assert r.status_code == 201
        ids_.append((r.json()["id"], body))
    assert _grant(client, ids["a"], h["owner_a"], *ids_[0]).status_code == 200
    rej = client.post(f"{ORG.format(ids['a'])}/approvals/{ids_[1][0]}/reject", json={**ids_[1][1], "reason": "no"},
                      headers=h["owner_a"])
    assert rej.status_code == 200
    assert post_approval(client, ids["b"], h["owner_b"], key="key-b-0000001").status_code == 201
    return ids_


# ---------------------------------------------------------------- dashboard
def test_dashboard_in_progress_and_completed_counts(env):
    client, ids, h, Session = env
    db = Session()
    uid = db.query(User).filter_by(email="owner_a@t.local").one().id
    ub = db.query(User).filter_by(email="owner_b@t.local").one().id
    for org, owner, statuses in ((ids["a"], uid, ["pending", "approved", "in_progress", "in_progress", "completed",
                                                  "completed", "completed", "rejected"]),
                                 (ids["b"], ub, ["in_progress", "completed"])):
        set_rls_org(db, org)
        from tests.task_state_helpers import make_task
        for i, s in enumerate(statuses):
            make_task(db, company_id=org, title=f"t{i}", status=s, created_by=owner)
        db.commit()
    db.close()
    d = client.get(f"/api/companies/{ids['a']}/dashboard", headers=h["owner_a"]).json()
    assert (d["tasks_pending"], d["tasks_approved"], d["tasks_rejected"]) == (1, 1, 1)   # old fields unchanged
    assert (d["tasks_in_progress"], d["tasks_completed"], d["tasks_total"]) == (2, 3, 8)
    db_ = client.get(f"/api/companies/{ids['b']}/dashboard", headers=h["owner_b"]).json()
    assert (db_["tasks_in_progress"], db_["tasks_completed"], db_["tasks_total"]) == (1, 1, 2)
    assert client.get(f"/api/companies/{ids['a']}/dashboard", headers=h["owner_b"]).status_code in (403, 404)
    empty = client.get(f"/api/companies/{ids['a']}/dashboard", headers=h["viewer_a"])
    assert empty.status_code == 200 and empty.json()["tasks_completed"] == 3   # viewer has tasks.read


# ---------------------------------------------------------------- approvals
def test_approvals_status_filter_and_unfiltered_unchanged(env):
    client, ids, h, _ = env
    _seed_approvals(client, ids, h)
    base = ORG.format(ids["a"]) + "/approvals"
    full = client.get(base, headers=h["viewer_a"]).json()
    assert len(full["items"]) == 4 and set(full) == {"items", "next_cursor"}
    for st, n in (("pending", 2), ("granted", 1), ("rejected", 1)):
        items = client.get(base, params={"status": st}, headers=h["viewer_a"]).json()["items"]
        assert len(items) == n and {i["status"] for i in items} == {st}
    # pagination applies to the filtered set
    p1 = client.get(base, params={"status": "pending", "limit": 1}, headers=h["viewer_a"]).json()
    assert len(p1["items"]) == 1 and p1["next_cursor"]
    p2 = client.get(base, params={"status": "pending", "limit": 1, "cursor": p1["next_cursor"]},
                    headers=h["viewer_a"]).json()
    assert len(p2["items"]) == 1 and p2["next_cursor"] is None and p2["items"][0]["id"] != p1["items"][0]["id"]


def test_approvals_status_filter_validation(env):
    client, ids, h, _ = env
    base = ORG.format(ids["a"]) + "/approvals"
    for bad in ("bogus", "PENDING", "consumed", ""):
        r = client.get(base, params={"status": bad}, headers=h["viewer_a"])
        assert r.status_code == 422, bad
        assert r.json()["code"] == "validation_error"


def test_approvals_summary(env):
    client, ids, h, _ = env
    url = ORG.format(ids["a"]) + "/approvals/summary"
    zero = client.get(url, headers=h["viewer_a"])
    assert zero.status_code == 200
    assert zero.json() == {"counts": {"pending": 0, "granted": 0, "rejected": 0}, "total": 0}
    ids_ = _seed_approvals(client, ids, h)
    s = client.get(url, headers=h["viewer_a"]).json()
    assert s == {"counts": {"pending": 2, "granted": 1, "rejected": 1}, "total": 4}
    # org B only sees its own
    sb = client.get(ORG.format(ids["b"]) + "/approvals/summary", headers=h["owner_b"]).json()
    assert sb == {"counts": {"pending": 1, "granted": 0, "rejected": 0}, "total": 1}
    # /approvals/{id} still resolves, and "summary" is not treated as an id
    assert client.get(ORG.format(ids["a"]) + f"/approvals/{ids_[0][0]}", headers=h["viewer_a"]).status_code == 200
    assert client.get(ORG.format(ids["a"]) + "/approvals/does-not-exist", headers=h["viewer_a"]).status_code == 404


def test_approvals_summary_and_filter_tenant_isolation_and_auth(env):
    client, ids, h, _ = env
    _seed_approvals(client, ids, h)
    # org B user cannot read org A summary / filtered list (non-member => 404, same as the rest of the API)
    assert client.get(ORG.format(ids["a"]) + "/approvals/summary", headers=h["owner_b"]).status_code == 404
    assert client.get(ORG.format(ids["a"]) + "/approvals", params={"status": "pending"},
                      headers=h["owner_b"]).status_code == 404
    # org B's filtered list never contains org A rows
    items = client.get(ORG.format(ids["b"]) + "/approvals", params={"status": "pending"},
                       headers=h["owner_b"]).json()["items"]
    assert len(items) == 1 and all(i["organization_id"] == ids["b"] for i in items)
    # unauthenticated
    assert client.get(ORG.format(ids["a"]) + "/approvals/summary").status_code in (401, 403)


# ---------------------------------------------------------------- audit events
def _audit(client, org, hdrs, **params):
    r = client.get(ORG.format(org) + "/audit-events", params=params, headers=hdrs)
    return r


def test_audit_filters(env):
    client, ids, h, Session = env
    _seed_approvals(client, ids, h)
    base = _audit(client, ids["a"], h["owner_a"]).json()
    all_items = base["items"]
    assert set(base) == {"items", "next_cursor"} and len(all_items) >= 8
    seqs = [i["seq"] for i in all_items]
    assert seqs == sorted(seqs, reverse=True)
    # exact action
    r = _audit(client, ids["a"], h["owner_a"], action="approval.granted").json()["items"]
    assert len(r) == 1 and r[0]["action"] == "approval.granted"
    # a bare prefix without '*' is an exact match => nothing
    assert _audit(client, ids["a"], h["owner_a"], action="approval").json()["items"] == []
    # prefix with trailing '*'
    r = _audit(client, ids["a"], h["owner_a"], action="approval.*").json()["items"]
    assert len(r) == 4 + 2 and all(i["action"].startswith("approval.") for i in r)
    # LIKE wildcards in the value are literal
    assert _audit(client, ids["a"], h["owner_a"], action="approval%*").json()["items"] == []
    assert _audit(client, ids["a"], h["owner_a"], action="approva_.*").json()["items"] == []
    # actor
    db = Session()
    admin = db.query(User).filter_by(email="admin_a@t.local").one().id
    db.close()
    r = _audit(client, ids["a"], h["owner_a"], actor_user_id=admin).json()["items"]
    assert len(r) >= 4 and {i["actor_user_id"] for i in r} == {admin}   # incl. authz.allow for writes
    # target_type
    r = _audit(client, ids["a"], h["owner_a"], target_type="approval").json()["items"]
    assert len(r) == 6 and {i["target_type"] for i in r} == {"approval"}
    assert _audit(client, ids["a"], h["owner_a"], target_type="nothing").json()["items"] == []
    # combined filters
    r = _audit(client, ids["a"], h["owner_a"], action="approval.requested", actor_user_id=admin,
               target_type="approval").json()["items"]
    assert len(r) == 4
    # time window
    now = now_utc()
    past, future = (now - timedelta(hours=1)).isoformat(), (now + timedelta(hours=1)).isoformat()
    n_all = len(_audit(client, ids["a"], h["owner_a"], limit=200).json()["items"])
    assert len(_audit(client, ids["a"], h["owner_a"], since=past, limit=200).json()["items"]) == n_all
    assert _audit(client, ids["a"], h["owner_a"], since=future).json()["items"] == []
    assert _audit(client, ids["a"], h["owner_a"], until=past).json()["items"] == []
    assert len(_audit(client, ids["a"], h["owner_a"], since=past, until=future, limit=200).json()["items"]) == n_all
    naive = (now - timedelta(hours=1)).replace(tzinfo=None).isoformat()
    assert _audit(client, ids["a"], h["owner_a"], since=naive).status_code == 200
    # pagination keeps working with a filter
    p1 = _audit(client, ids["a"], h["owner_a"], action="approval.*", limit=4).json()
    p2 = _audit(client, ids["a"], h["owner_a"], action="approval.*", limit=4, cursor=p1["next_cursor"]).json()
    assert len(p1["items"]) == 4 and len(p2["items"]) == 2 and p2["next_cursor"] is None
    assert max(i["seq"] for i in p2["items"]) < min(i["seq"] for i in p1["items"])


def test_audit_filter_validation_and_permission(env):
    client, ids, h, _ = env
    for params in ({"since": "yesterday"}, {"until": "2025-13-99"}, {"actor_user_id": "abc"}, {"actor_user_id": 0},
                   {"action": ""}, {"target_type": "x" * 81},
                   {"since": "2030-01-02T00:00:00Z", "until": "2030-01-01T00:00:00Z"}):
        r = _audit(client, ids["a"], h["owner_a"], **params)
        assert r.status_code == 422, params
    assert _audit(client, ids["a"], h["owner_a"], since="2030-01-02T00:00:00Z", until="2030-01-01T00:00:00Z"
                  ).json()["code"] == "invalid_time_range"
    # viewer lacks audit.read
    assert _audit(client, ids["a"], h["viewer_a"], action="approval.*").status_code == 403


def test_audit_filters_tenant_isolation_and_chain_still_valid(env):
    client, ids, h, Session = env
    _seed_approvals(client, ids, h)
    db = Session()
    owner_b = db.query(User).filter_by(email="owner_b@t.local").one().id
    admin_a = db.query(User).filter_by(email="admin_a@t.local").one().id
    db.close()
    # org B only sees its own event even when filtering for org A's actor/action
    r = _audit(client, ids["b"], h["owner_b"], action="approval.*").json()["items"]
    assert len(r) == 1 and r[0]["organization_id"] == ids["b"] and r[0]["actor_user_id"] == owner_b
    assert _audit(client, ids["b"], h["owner_b"], actor_user_id=admin_a).json()["items"] == []
    # non-member of A is refused
    assert _audit(client, ids["a"], h["owner_b"], action="approval.*").status_code == 404
    assert client.get(ORG.format(ids["a"]) + "/audit-events/verify", headers=h["owner_a"]).json()["valid"] is True
