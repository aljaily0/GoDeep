"""Deprecation signalling of the legacy ungoverned agent run route: headers on every response, unchanged bodies,
structured WARNING log, bounded counter, OpenAPI flag. Runs on SQLite and (TEST_DATABASE_URL) PostgreSQL."""
import json
import logging

import pytest

from app.config import settings
from app.legacy_deprecation import DEPRECATED_SINCE_UNIX, SUNSET_HTTP_DATE
from app.metrics import LEGACY_AGENT_RUN_CALLS
from app.models import Agent
from tests.test_enterprise_core import env  # noqa: F401  (fixture used by sw)
from tests.test_legacy_software_rls_increment7 import sw  # noqa: F401  (fixture)

BODY = {"goal": "make a plan please"}


@pytest.fixture(autouse=True)
def _legacy_on(monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", None)
    monkeypatch.setattr(settings, "openai_model", None)
    monkeypatch.setattr(settings, "allow_legacy_agent_run", True)


def _agent(Session, org, tools):
    db = Session()
    a = Agent(company_id=org, name="legacy-dep", purpose="ops", allowed_tools_json=json.dumps(tools), is_enabled=True)
    db.add(a); db.commit()
    aid = a.id
    db.close()
    return aid


def _assert_headers(r, org):
    assert r.headers["Deprecation"] == f"@{DEPRECATED_SINCE_UNIX}"
    assert r.headers["Sunset"] == SUNSET_HTTP_DATE
    assert r.headers["Link"] == f'</api/v1/organizations/{org}/agent-executions>; rel="successor-version"'


def _count():
    return LEGACY_AGENT_RUN_CALLS._value.get()


def test_success_has_headers_unchanged_body_log_and_counter(sw, caplog):
    client, ids, h, Session = sw
    org = ids["a"]
    aid = _agent(Session, org, ["plan.generate", "task.create"])
    before = _count()
    with caplog.at_level(logging.WARNING, logger="ai_business_os.legacy_deprecation"):
        r = client.post(f"/api/companies/{org}/agents/{aid}/run", json=BODY, headers=h["operator_a"])
    assert r.status_code == 200, r.text
    _assert_headers(r, org)
    assert set(r.json()) == {"execution_id", "agent_id", "agent", "status", "source", "created_tasks"}
    assert r.json()["status"] == "completed"
    assert _count() == before + 1
    recs = [x for x in caplog.records if getattr(x, "event", "") == "legacy.agent_run.deprecated_call"]
    assert len(recs) == 1 and recs[0].levelno == logging.WARNING
    assert (recs[0].organization_id, recs[0].agent_id) == (org, aid) and isinstance(recs[0].user_id, int)
    assert BODY["goal"] not in caplog.text


def test_route_errors_carry_headers(sw):
    client, ids, h, Session = sw
    org = ids["a"]
    r404 = client.post(f"/api/companies/{org}/agents/999999/run", json=BODY, headers=h["operator_a"])
    assert r404.status_code == 404
    _assert_headers(r404, org)
    aid = _agent(Session, org, ["plan.generate"])          # lacks task.create
    r403 = client.post(f"/api/companies/{org}/agents/{aid}/run", json=BODY, headers=h["operator_a"])
    assert r403.status_code == 403
    _assert_headers(r403, org)
    rperm = client.post(f"/api/companies/{org}/agents/{aid}/run", json=BODY, headers=h["viewer_a"])
    assert rperm.status_code == 403
    _assert_headers(rperm, org)


def test_production_gate_response_unchanged_but_signalled(sw, monkeypatch):
    client, ids, h, Session = sw
    org = ids["a"]
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "allow_legacy_agent_run", None)
    r = client.post(f"/api/companies/{org}/agents/1/run", json=BODY, headers=h["owner_a"])
    assert r.status_code == 403 and "Legacy ungoverned" in r.text
    _assert_headers(r, org)


def test_other_routes_have_no_deprecation_headers(sw):
    client, ids, h, Session = sw
    r = client.get(f"/api/companies/{ids['a']}/tasks", headers=h["operator_a"])
    assert "Deprecation" not in r.headers and "Sunset" not in r.headers


def test_openapi_marks_route_deprecated(sw):
    client = sw[0]
    spec = client.get("/openapi.json").json()
    op = spec["paths"]["/api/companies/{company_id}/agents/{agent_id}/run"]["post"]
    assert op["deprecated"] is True
