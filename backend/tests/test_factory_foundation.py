"""Software Product Manufacturing Center, Increment B foundation: product registry, versions, workflow DAG and station
jobs, bounded retries, rework revisions, traceability, timeline/outbox/audit, control-room overview, tenant isolation.

Every test runs on in-memory SQLite and, with TEST_DATABASE_URL, on PostgreSQL (`env` fixture). The `pg_role` tests also run
the API as a NOSUPERUSER NOBYPASSRLS role so the database itself enforces isolation and append-only history.
"""
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.enterprise_core import RLS_PROTECTED_TABLES, rls_policy_problems
from app.models import EnterpriseAuditEvent, FactoryEvent, OutboxEvent
from tests.test_enterprise_core import env  # noqa: F401  (fixture)
from tests.test_persistence_increment4 import role_env  # noqa: F401  (fixture)

F = "/api/v1/organizations/{o}/factory"
FACTORY_TABLES = ("factory_products", "factory_product_versions", "factory_jobs", "factory_trace_links", "factory_events")


def base(o):
    return F.format(o=o)


def ik(hdrs):
    """Every state-creating factory POST carries the shared Idempotency-Key contract: a fresh key per call."""
    return {**hdrs, "Idempotency-Key": f"test-{uuid.uuid4().hex}"}


def make_product(client, org, hdrs, key="hms", template="prototype_only", **extra):
    body = {"key": key, "name": f"Product {key}", "family": "web_application", "workflow_template": template, **extra}
    r = client.post(f"{base(org)}/products", json=body, headers=ik(hdrs))
    assert r.status_code == 201, r.text
    return r.json()


def jobs_by_station(client, org, hdrs, pid):
    r = client.get(f"{base(org)}/products/{pid}", headers=hdrs)
    assert r.status_code == 200, r.text
    return {j["station_id"]: j for j in r.json()["current_jobs"]}


def move(client, org, hdrs, job_id, status, reason=None, expect=200):
    body = {"status": status} if reason is None else {"status": status, "reason": reason}
    r = client.post(f"{base(org)}/jobs/{job_id}/transition", json=body, headers=ik(hdrs))
    assert r.status_code == expect, (status, r.status_code, r.text)
    return r.json()


# --- idempotency ------------------------------------------------------------------------------------------------------
def test_factory_posts_require_and_replay_the_idempotency_key(env):  # noqa: F811
    client, ids, h, _ = env
    a = ids["a"]
    body = {"key": "idem", "name": "Idem", "family": "web_application", "workflow_template": "prototype_only"}
    assert client.post(f"{base(a)}/products", json=body, headers=h["owner_a"]).json()["code"] == "idempotency_key_required"
    hk = {**h["owner_a"], "Idempotency-Key": "factory-idem-0001"}
    first = client.post(f"{base(a)}/products", json=body, headers=hk)
    again = client.post(f"{base(a)}/products", json=body, headers=hk)
    assert first.status_code == again.status_code == 201 and again.headers.get("Idempotent-Replay") == "true"
    assert again.json()["id"] == first.json()["id"]
    assert client.post(f"{base(a)}/products", json={**body, "name": "Other"}, headers=hk).status_code == 422
    assert len(client.get(f"{base(a)}/products", headers=h["owner_a"]).json()["items"]) == 1


# --- registries ---------------------------------------------------------------------------------------------------------
def test_registries_are_served_to_readers(env):  # noqa: F811
    client, ids, h, _ = env
    a = ids["a"]
    r = client.get(f"{base(a)}/stations", headers=h["viewer_a"])
    assert r.status_code == 200 and len(r.json()["items"]) == 18 and r.json()["phases"][0] == "discover"
    fam = client.get(f"{base(a)}/families", headers=h["viewer_a"]).json()
    mobile = next(f for f in fam["items"] if f["id"] == "mobile_application")
    assert mobile["support"]["build"] == "no" and mobile["limitations"]
    tpl = client.get(f"{base(a)}/workflow-templates", headers=h["viewer_a"]).json()
    assert {t["id"] for t in tpl["items"]} == {"full_product", "backend_service", "prototype_only"} and ["S14", "S15"] in tpl["gates"]
    ts = client.get(f"{base(a)}/trace-schema", headers=h["viewer_a"]).json()
    assert "requirement" in ts["node_types"] and "requirement" not in ts["available_node_types"]
    # non-member: 404 (never reveals the organization)
    assert client.get(f"{base(a)}/stations", headers=h["owner_b"]).status_code == 404


# --- products -----------------------------------------------------------------------------------------------------------
def test_product_registry_validation_permissions_paging_and_isolation(env):  # noqa: F811
    client, ids, h, _ = env
    a, b = ids["a"], ids["b"]
    p = make_product(client, a, h["owner_a"], key="hospital-system", classification="confidential")
    assert p["status"] == "draft" and p["workflow_revision"] == 0 and p["classification"] == "confidential"
    body = {"key": "x-one", "name": "X one", "family": "web_application"}
    assert client.post(f"{base(a)}/products", json=body, headers=ik(h["viewer_a"])).status_code == 403       # read-only role
    for bad, code in (({**body, "key": "Bad Key"}, "invalid_key"), ({**body, "family": "cobol"}, "unknown_family"),
                      ({**body, "workflow_template": "nope"}, "unknown_template"),
                      ({**body, "key": "hospital-system"}, "product_key_exists")):
        r = client.post(f"{base(a)}/products", json=bad, headers=ik(h["owner_a"]))
        assert r.json()["code"] == code, (bad, r.text)
    assert client.post(f"{base(a)}/products", json={**body, "extra": 1}, headers=ik(h["owner_a"])).status_code == 422
    # links must point at the same organization's records
    other = client.post("/api/companies/{c}/products".format(c=b), json={"name": "B commercial"}, headers=h["owner_b"])
    if other.status_code in (200, 201):
        r = client.post(f"{base(a)}/products", json={**body, "business_product_id": other.json()["id"]}, headers=ik(h["owner_a"]))
        assert r.status_code == 422 and r.json()["code"] == "business_product_not_found"
    r = client.post(f"{base(a)}/products", json={**body, "repository_id": 999999}, headers=ik(h["owner_a"]))
    assert r.json()["code"] == "repository_not_found"
    for k in ("p-two", "p-three"):
        make_product(client, a, h["manager_a"], key=k)
    page = client.get(f"{base(a)}/products", params={"limit": 2}, headers=h["viewer_a"]).json()
    assert len(page["items"]) == 2 and page["next_cursor"]
    rest = client.get(f"{base(a)}/products", params={"limit": 2, "cursor": page["next_cursor"]}, headers=h["viewer_a"]).json()
    assert [x["key"] for x in rest["items"]] == ["p-three"] and rest["next_cursor"] is None
    # tenant isolation: org B sees nothing of A, and A's ids are 404 for B
    assert client.get(f"{base(b)}/products", headers=h["owner_b"]).json()["items"] == []
    assert client.get(f"{base(b)}/products/{p['id']}", headers=h["owner_b"]).status_code == 404
    assert client.get(f"{base(a)}/products/{p['id']}", headers=h["owner_b"]).status_code == 404
    assert client.post(f"{base(b)}/products/{p['id']}/versions", json={"version": "1.0.0"},
                       headers=ik(h["owner_b"])).status_code == 404


def test_versions_and_product_lifecycle(env):  # noqa: F811
    client, ids, h, _ = env
    a = ids["a"]
    p = make_product(client, a, h["owner_a"])
    pid = p["id"]
    r = client.post(f"{base(a)}/products/{pid}/versions", json={"version": "1.0.0", "notes": "first"}, headers=ik(h["admin_a"]))
    assert r.status_code == 201 and r.json()["status"] == "draft"
    assert client.post(f"{base(a)}/products/{pid}/versions", json={"version": "1.0.0"}, headers=ik(h["admin_a"])).json()["code"] \
        == "version_exists"
    assert client.post(f"{base(a)}/products/{pid}/versions", json={"version": "bad version"},
                       headers=ik(h["admin_a"])).json()["code"] == "invalid_version"
    assert client.get(f"{base(a)}/products/{pid}/versions", headers=h["viewer_a"]).json()["items"][0]["version"] == "1.0.0"
    st = lambda s, reason="because": client.post(f"{base(a)}/products/{pid}/status",  # noqa: E731
                                                 json={"status": s, "reason": reason}, headers=ik(h["owner_a"]))
    assert st("retired").json()["code"] == "invalid_product_transition"          # draft cannot retire
    assert st("active").json()["status"] == "active"
    assert st("on_hold").json()["status"] == "on_hold"
    assert st("active").json()["status"] == "active"
    assert st("cancelled").json()["status"] == "cancelled"
    assert st("active").status_code == 409                                         # terminal
    assert client.post(f"{base(a)}/products/{pid}/versions", json={"version": "2.0.0"}, headers=ik(h["admin_a"])).json()["code"] \
        == "product_closed"


# --- workflow, jobs, retries, gates, rework ------------------------------------------------------------------------------
def test_workflow_follows_the_dag_with_bounded_retries_gates_and_rework(env):  # noqa: F811
    client, ids, h, _ = env
    a = ids["a"]
    pid = make_product(client, a, h["owner_a"])["id"]                  # prototype_only: S01 S02 S05 S06 S07
    r = client.post(f"{base(a)}/products/{pid}/workflow/start", json={"max_attempts": 2}, headers=ik(h["manager_a"]))
    assert r.status_code == 201 and r.json()["product"]["status"] == "active"
    assert {j["station_id"]: j["status"] for j in r.json()["jobs"]} == {
        "S01": "ready", "S02": "pending", "S05": "pending", "S06": "pending", "S07": "pending"}
    assert client.post(f"{base(a)}/products/{pid}/workflow/start", json={}, headers=ik(h["manager_a"])).json()["code"] \
        == "workflow_already_started"
    j = jobs_by_station(client, a, h["viewer_a"], pid)
    # a pending station cannot be forced ready while its predecessors are unfinished
    assert move(client, a, h["owner_a"], j["S02"]["id"], "ready", expect=409)["code"] == "dependencies_pending"
    assert move(client, a, h["owner_a"], j["S02"]["id"], "running", expect=409)["code"] == "invalid_job_transition"
    assert move(client, a, h["viewer_a"], j["S01"]["id"], "running", expect=403)["code"] == "permission_denied"
    assert move(client, a, h["owner_a"], j["S01"]["id"], "running")["attempt"] == 1
    move(client, a, h["owner_a"], j["S01"]["id"], "completed")
    j = jobs_by_station(client, a, h["viewer_a"], pid)
    assert j["S01"]["status"] == "completed" and j["S02"]["status"] == "ready"   # promoted by the DAG
    s02 = j["S02"]["id"]
    move(client, a, h["owner_a"], s02, "running")
    assert move(client, a, h["owner_a"], s02, "failed", expect=409)["code"] == "reason_required"
    move(client, a, h["owner_a"], s02, "failed", "sandbox timeout (300 s)")       # a timeout is a failure
    move(client, a, h["owner_a"], s02, "ready")                                   # retry 1
    assert move(client, a, h["owner_a"], s02, "running")["attempt"] == 2
    move(client, a, h["owner_a"], s02, "failed", "failed again")
    assert move(client, a, h["owner_a"], s02, "ready", expect=409)["code"] == "retry_limit_reached"
    # rework from S02: new revision; S02 and its descendants are redone, S01 stays completed
    r = client.post(f"{base(a)}/products/{pid}/workflow/rework", json={"station_id": "S02", "reason": "requirements unclear"},
                    headers=ik(h["owner_a"]))
    assert r.status_code == 201 and r.json()["product"]["workflow_revision"] == 1
    assert [x["station_id"] for x in r.json()["jobs"]] == ["S02", "S05", "S06", "S07"]
    j = jobs_by_station(client, a, h["viewer_a"], pid)
    assert j["S01"]["workflow_revision"] == 0 and j["S01"]["status"] == "completed"
    assert j["S02"]["workflow_revision"] == 1 and j["S02"]["status"] == "ready" and j["S05"]["status"] == "pending"
    all_jobs = client.get(f"{base(a)}/products/{pid}/jobs", headers=h["viewer_a"]).json()
    assert all_jobs["workflow_revision"] == 1 and len(all_jobs["items"]) == 9          # history kept (5 + 4)
    # drive to the human gate: S07 can never be completed through the generic transition
    for sid in ("S02", "S05", "S06"):
        job_id = jobs_by_station(client, a, h["viewer_a"], pid)[sid]["id"]
        move(client, a, h["owner_a"], job_id, "running")
        move(client, a, h["owner_a"], job_id, "completed")
    s07 = jobs_by_station(client, a, h["viewer_a"], pid)["S07"]
    assert s07["status"] == "ready"
    move(client, a, h["owner_a"], s07["id"], "running")
    assert move(client, a, h["owner_a"], s07["id"], "completed", expect=409)["code"] == "gate_requires_decision"
    # a paused product freezes its jobs
    client.post(f"{base(a)}/products/{pid}/status", json={"status": "on_hold", "reason": "budget review"}, headers=ik(h["owner_a"]))
    assert move(client, a, h["owner_a"], s07["id"], "waiting", "awaiting reviewer", expect=409)["code"] == "product_not_active"
    # rework is bounded by the template (prototype_only: 5)
    client.post(f"{base(a)}/products/{pid}/status", json={"status": "active", "reason": "resumed"}, headers=ik(h["owner_a"]))
    codes = [client.post(f"{base(a)}/products/{pid}/workflow/rework", json={"station_id": "S06", "reason": "iterate"},
                         headers=ik(h["owner_a"])).status_code for _ in range(5)]
    assert codes == [201, 201, 201, 201, 409]


# --- timeline, outbox, audit, overview ----------------------------------------------------------------------------------
def test_every_change_lands_in_timeline_outbox_and_audit_and_the_overview_is_honest(env):  # noqa: F811
    client, ids, h, Session = env
    a, b = ids["a"], ids["b"]
    pid = make_product(client, a, h["owner_a"], key="erp", template="full_product")["id"]
    client.post(f"{base(a)}/products/{pid}/workflow/start", json={}, headers=ik(h["owner_a"]))
    s01 = jobs_by_station(client, a, h["viewer_a"], pid)["S01"]["id"]
    move(client, a, h["owner_a"], s01, "running")
    ev = client.get(f"{base(a)}/events", params={"product_id": pid}, headers=h["viewer_a"]).json()
    types = [e["event_type"] for e in ev["items"]]
    assert types == ["aurora.factory.product_created.v1", "aurora.factory.workflow_started.v1",
                     "aurora.factory.job_transitioned.v1"]
    last = ev["items"][-1]
    assert last["tenant_id"] == a and last["trace_id"] and last["station_id"] == "S01" and last["result"] == "running"
    assert last["actor_type"] == "user" and last["details"]["from_status"] == "ready"
    seqs = [e["seq"] for e in ev["items"]]
    assert seqs == sorted(seqs)
    page = client.get(f"{base(a)}/events", params={"limit": 1}, headers=h["viewer_a"]).json()
    nxt = client.get(f"{base(a)}/events", params={"limit": 1, "cursor": page["next_cursor"]}, headers=h["viewer_a"]).json()
    assert page["has_more"] and nxt["items"][0]["seq"] > page["items"][0]["seq"]
    assert client.get(f"{base(a)}/events", params={"cursor": "!!bad!!"}, headers=h["viewer_a"]).json()["code"] \
        == "invalid_cursor"
    with Session() as db:
        outbox_ids = set(db.execute(select(OutboxEvent.id).where(OutboxEvent.organization_id == a,
                                                                 OutboxEvent.aggregate_type == "factory_product")).scalars())
        assert {e["id"] for e in ev["items"]} <= outbox_ids                 # timeline id == outbox event id
        actions = set(db.execute(select(EnterpriseAuditEvent.action).where(EnterpriseAuditEvent.organization_id == a)).scalars())
        assert {"factory.product.created", "factory.workflow.started", "factory.job.transitioned"} <= actions
    ov = client.get(f"{base(a)}/overview", headers=h["viewer_a"]).json()
    st = {s["station_id"]: s for s in ov["stations"]}
    assert st["S01"]["status"] == "RUNNING" and st["S01"]["active_jobs"] == 1
    assert st["S02"]["status"] == "IDLE" and st["S02"]["failure_rate"] is None       # no outcome yet: not 0
    assert ov["kpis"]["active_products"] == 1 and ov["kpis"]["active_jobs"] == 1
    assert ov["kpis"]["successful_builds"] is None and ov["unavailable_reason"] and ov["delivery"] == "polling"
    assert ov["products"][0]["stations"] == ["S01"]
    # org B sees an empty factory, never A's
    ovb = client.get(f"{base(b)}/overview", headers=h["owner_b"]).json()
    assert ovb["products"] == [] and all(s["status"] == "IDLE" for s in ovb["stations"])
    assert client.get(f"{base(b)}/events", headers=h["owner_b"]).json()["items"] == []
    assert client.get(f"{base(b)}/events", params={"product_id": pid}, headers=h["owner_b"]).status_code == 404


# --- traceability -------------------------------------------------------------------------------------------------------
def test_trace_links_are_validated_tenant_scoped_and_report_orphans(env):  # noqa: F811
    client, ids, h, _ = env
    a, b = ids["a"], ids["b"]
    pid = make_product(client, a, h["owner_a"], key="crm")["id"]
    client.post(f"{base(a)}/products/{pid}/workflow/start", json={}, headers=ik(h["owner_a"]))
    s01 = jobs_by_station(client, a, h["viewer_a"], pid)["S01"]["id"]
    t = client.post(f"/api/v1/organizations/{a}/tasks", json={"title": "Implement login"},
                    headers={**h["owner_a"], "Idempotency-Key": "factory-task-0001"})
    assert t.status_code == 201, t.text
    task_id = t.json()["id"]
    link = {"from_type": "job", "from_id": str(s01), "relation": "worked_on", "to_type": "task", "to_id": str(task_id)}
    r = client.post(f"{base(a)}/products/{pid}/trace-links", json=link, headers=ik(h["owner_a"]))
    assert r.status_code == 201 and r.json()["relation"] == "worked_on"
    assert client.post(f"{base(a)}/products/{pid}/trace-links", json=link, headers=ik(h["owner_a"])).json()["code"] \
        == "trace_link_exists"
    bad = [({**link, "relation": "deployed_as"}, "link_not_allowed"),
           ({**link, "to_id": "999999"}, "trace_node_not_found"),
           ({"from_type": "requirement", "from_id": "1", "relation": "realized_by", "to_type": "task", "to_id": str(task_id)},
            "node_type_not_available"),
           ({**link, "from_id": "not-a-number"}, "trace_node_not_found")]
    for body, code in bad:
        assert client.post(f"{base(a)}/products/{pid}/trace-links", json=body, headers=ik(h["owner_a"])).json()["code"] == code
    # B's task cannot be linked into A's product
    tb = client.post(f"/api/v1/organizations/{b}/tasks", json={"title": "B task"},
                     headers={**h["owner_b"], "Idempotency-Key": "factory-task-0002"}).json()["id"]
    r = client.post(f"{base(a)}/products/{pid}/trace-links", json={**link, "to_id": str(tb)}, headers=ik(h["owner_a"]))
    assert r.json()["code"] == "trace_node_not_found"
    listed = client.get(f"{base(a)}/products/{pid}/trace-links", headers=h["viewer_a"]).json()
    assert len(listed["items"]) == 1
    assert listed["orphans"] == [{"type": "job", "id": str(s01)}]      # the job has no product-version context yet


# --- PostgreSQL: the database enforces isolation and append-only history ----------------------------------------------------
def test_pg_factory_tables_are_rls_protected_append_only_and_isolated_under_the_app_role(role_env):  # noqa: F811
    client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role = role_env
    a, b = ids["a"], ids["b"]
    assert set(FACTORY_TABLES) <= set(RLS_PROTECTED_TABLES)
    with app_engine.connect() as c:
        assert rls_policy_problems(c) == []
    pa = make_product(client, a, h["owner_a"], key="pg-a")["id"]
    pb = make_product(client, b, h["owner_b"], key="pg-b")["id"]
    client.post(f"{base(a)}/products/{pa}/workflow/start", json={}, headers=ik(h["owner_a"]))
    with app_engine.begin() as c:
        c.execute(text("SELECT set_config('app.current_org_id', :o, true)"), {"o": str(b)})
        assert c.execute(text("SELECT count(*) FROM factory_products")).scalar() == 1           # only B's row
        assert c.execute(text("SELECT count(*) FROM factory_jobs")).scalar() == 0
        assert c.execute(text("UPDATE factory_products SET name = 'x' WHERE id = :p"), {"p": pa}).rowcount == 0
    with app_engine.begin() as c:                                    # no tenant scope: nothing visible
        assert c.execute(text("SELECT count(*) FROM factory_events")).scalar() == 0
    with pytest.raises(DBAPIError, match="append-only"):
        with app_engine.begin() as c:
            c.execute(text("SELECT set_config('app.current_org_id', :o, true)"), {"o": str(a)})
            c.execute(text("UPDATE factory_events SET result = 'forged'"))
    with pytest.raises(DBAPIError, match="append-only"):
        with owner_engine.begin() as c:                              # the owner too, even with every row visible
            c.execute(text("SELECT set_config('app.rls_system', 'on', true)"))
            c.execute(text("DELETE FROM factory_events"))
    with OwnerSession() as db:
        assert db.execute(select(FactoryEvent).where(FactoryEvent.organization_id == a)).first() is not None
    assert pb
