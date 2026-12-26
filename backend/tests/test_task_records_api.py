"""v1 read routes for task plan / artifacts / verification records: tenant scoping, permissions, plan retrieval."""
import pytest

from app.models import ExecutionArtifact, Membership, Task, VerificationRecord
from app.task_lifecycle import save_plan, transition
from tests.test_enterprise_core import env  # noqa: F401  (fixture)

ORG = "/api/v1/organizations/{}"


@pytest.fixture
def renv(env):
    client, ids, h, Session = env
    db = Session()
    tasks = {}
    for name, org in (("a", ids["a"]), ("b", ids["b"])):
        uid = db.query(Membership).filter_by(company_id=org, role="owner").first().user_id
        t = Task(company_id=org, title=f"task {name}", created_by=uid)
        db.add(t)
        db.flush()
        transition(db, t, "APPROVED", actor_user_id=uid, operation="approved")
        tasks[name] = t.id
    task_a = db.get(Task, tasks["a"])
    save_plan(db, task_a, [{"title": "step one"}, {"title": "step two", "depends_on": [0]}], "manual", summary="p1")
    save_plan(db, task_a, [{"title": "only"}], "manual", summary="p2")
    for cls, kind in (("internal", "k_int"), ("restricted", "k_res")):
        db.add(ExecutionArtifact(id=f"{kind}-0000-0000-0000-000000000000"[:36], organization_id=ids["a"], task_id=tasks["a"],
                                 kind=kind, media_type="application/json", content='{"x":1}', size_bytes=7,
                                 sha256="a" * 64, classification=cls, producer="test"))
    db.flush()
    db.add(VerificationRecord(id="v" * 36, organization_id=ids["a"], task_id=tasks["a"], verifier="t",
                              verifier_kind="deterministic", subject_digest="b" * 64, verdict="pass"))
    db.commit()
    db.close()
    yield client, ids, h, tasks


def test_plan_returns_latest_version(renv):
    client, ids, h, tasks = renv
    r = client.get(ORG.format(ids["a"]) + f"/tasks/{tasks['a']}/plan", headers=h["viewer_a"]).json()
    assert r["plan"]["version"] == 2 and [s["title"] for s in r["steps"]] == ["only"]


def test_lists_and_content_gating(renv):
    client, ids, h, tasks = renv
    a = ORG.format(ids["a"]) + f"/tasks/{tasks['a']}"
    items = client.get(a + "/artifacts", headers=h["viewer_a"]).json()["items"]
    assert {i["kind"] for i in items} == {"k_int", "k_res"} and all("content" not in i for i in items)
    by = {i["kind"]: i["id"] for i in items}
    assert client.get(a + f"/artifacts/{by['k_int']}", headers=h["viewer_a"]).json()["json"] == {"x": 1}
    assert client.get(a + f"/artifacts/{by['k_res']}", headers=h["viewer_a"]).status_code == 403
    assert client.get(a + f"/artifacts/{by['k_res']}", headers=h["admin_a"]).status_code == 200
    v = client.get(a + "/verifications", headers=h["viewer_a"]).json()["items"]
    assert len(v) == 1 and v[0]["verdict"] == "pass"


def test_cross_tenant_is_404(renv):
    client, ids, h, tasks = renv
    for path in ("/plan", "/artifacts", "/verifications"):
        assert client.get(ORG.format(ids["b"]) + f"/tasks/{tasks['a']}" + path, headers=h["owner_b"]).status_code == 404
        assert client.get(ORG.format(ids["a"]) + f"/tasks/{tasks['a']}" + path, headers=h["owner_b"]).status_code == 404
    assert client.get(ORG.format(ids["b"]) + f"/tasks/{tasks['b']}/artifacts", headers=h["owner_b"]).json() == {"items": []}


def test_unknown_classification_is_gated_like_restricted(renv, env):
    """QA finding (Phase 1): the content gate is deny-by-default; only public/internal are open to tasks.read."""
    client, ids, h, tasks = renv
    Session = env[3]
    db = Session()
    db.add(ExecutionArtifact(id="k_typo-000-0000-0000-000000000000"[:36], organization_id=ids["a"], task_id=tasks["a"],
                             kind="k_typo", media_type="application/json", content='{"x":2}', size_bytes=7,
                             sha256="c" * 64, classification="confidental", producer="test"))
    db.commit()
    db.close()
    a = ORG.format(ids["a"]) + f"/tasks/{tasks['a']}"
    aid = {i["kind"]: i["id"] for i in client.get(a + "/artifacts", headers=h["viewer_a"]).json()["items"]}["k_typo"]
    assert client.get(a + f"/artifacts/{aid}", headers=h["viewer_a"]).status_code == 403
    assert client.get(a + f"/artifacts/{aid}", headers=h["admin_a"]).status_code == 200
