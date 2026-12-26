"""/api/v1 contract governance (Phase 6 increment 4): permission guard on every route, problem+json errors, one shared
Idempotency-Key check, one opaque cursor contract, and the center capability manifest. SQLite; no network."""
import inspect
import re
from pathlib import Path

import pytest
from fastapi.routing import APIRoute

from app import api_contracts, center_manifest
from app.api import app
from app.event_contracts import CONTRACTS
from app.problem import ProblemError
from tests.test_enterprise_core import env  # noqa: F401  (fixture; the PostgreSQL parameter is deselected by -k "not postgres")

PROBLEM = "application/problem+json"
ORG = "/api/v1/organizations/{organization_id}"


def v1_routes():
    out = []
    for r in app.routes:
        if hasattr(r, "effective_route_contexts"):          # FastAPI >= 0.16x flattens included routers lazily
            out.extend(r.effective_route_contexts())
        elif isinstance(r, APIRoute):
            out.append(r)
    return [r for r in out if r.path.startswith("/api/v1")]


def walk(dep, acc=None):
    acc = [] if acc is None else acc
    for s in dep.dependencies:
        acc.append(s.call)
        walk(s, acc)
    return acc


def permission_of(route):
    for c in walk(route.dependant):
        if "require_permission" in getattr(c, "__qualname__", ""):
            return next(x.cell_contents for x in c.__closure__ if isinstance(x.cell_contents, str))
    return None


def methods(route):
    return sorted(route.methods - {"HEAD", "OPTIONS"})


# (a) guard: every /api/v1 route is permission-guarded, or is an explicitly justified inline platform-operator route.
PLATFORM_OPERATOR_INLINE = "guarded inline by is_platform_operator(user) (403 platform_operator_required); verified below"


def test_every_v1_route_is_guarded_or_allowlisted():
    routes = v1_routes()
    assert len(routes) > 70
    unguarded = [(methods(r), r.path) for r in routes if permission_of(r) is None]
    assert unguarded and all(p.startswith("/api/v1/platform/") for _, p in unguarded), unguarded
    assert {p for _, p in unguarded} == {
        "/api/v1/platform/ai-providers", "/api/v1/platform/ai-providers/{provider_id}/disable",
        "/api/v1/platform/ai-providers/{provider_id}/enable", "/api/v1/platform/outbox/dead-letters",
        "/api/v1/platform/outbox/dead-letters/{event_id}/requeue"}


def test_platform_routes_refuse_non_operators(env):
    client, ids, h, Session = env
    for r in v1_routes():
        if permission_of(r) is None:
            path = r.path.replace("{provider_id}", "x").replace("{event_id}", "00000000-0000-0000-0000-000000000001")
            for m in methods(r):
                resp = client.request(m, path, json={"reason": "a valid reason text here"},
                                      headers={**h["owner_a"], "Idempotency-Key": "contract-key-0001"})
                assert resp.status_code == 403, (m, path, resp.status_code, resp.text)
                assert resp.headers["content-type"].startswith(PROBLEM)


# (b) problem+json on 404 / 403 / 422 / 400 / 428 / 401 samples
def test_error_responses_are_problem_json(env):
    client, ids, h, Session = env
    a, b = ids["a"], ids["b"]
    samples = {
        "404 non-member org": client.get(f"/api/v1/organizations/{b}/tasks", headers=h["owner_a"]),
        "404 unknown task": client.get(f"/api/v1/organizations/{a}/tasks/999999", headers=h["owner_a"]),
        "403 viewer create": client.post(f"/api/v1/organizations/{a}/tasks", json={"title": "abcd"},
                                         headers={**h["viewer_a"], "Idempotency-Key": "contract-key-0001"}),
        "422 bad limit": client.get(f"/api/v1/organizations/{a}/tasks?limit=0", headers=h["owner_a"]),
        "422 bad body": client.post(f"/api/v1/organizations/{a}/tasks", json={},
                                    headers={**h["owner_a"], "Idempotency-Key": "contract-key-0001"}),
        "400 bad cursor": client.get(f"/api/v1/organizations/{a}/tasks?cursor=%21%21", headers=h["owner_a"]),
        "428 no key": client.post(f"/api/v1/organizations/{a}/tasks", json={"title": "abcd"}, headers=h["owner_a"]),
        "400 bad key": client.post(f"/api/v1/organizations/{a}/tasks", json={"title": "abcd"},
                                   headers={**h["owner_a"], "Idempotency-Key": "short"}),
    }
    expected = {"404 non-member org": 404, "404 unknown task": 404, "403 viewer create": 403, "422 bad limit": 422,
                "422 bad body": 422, "400 bad cursor": 400, "428 no key": 428, "400 bad key": 400}
    for name, resp in samples.items():
        assert resp.status_code == expected[name], (name, resp.status_code, resp.text)
        assert resp.headers["content-type"].startswith(PROBLEM), (name, resp.headers["content-type"])
        assert {"code", "status"} <= set(resp.json()), name


def test_unauthenticated_v1_request_is_problem_json(env):
    client, ids, h, Session = env
    resp = client.get(f"/api/v1/organizations/{ids['a']}/tasks")
    assert resp.status_code == 401 and resp.headers["content-type"].startswith(PROBLEM)


# (c) state-creating POST: Idempotency-Key through the shared check, or an explicit reason
TRANSITION = re.compile(r"/(start|complete|approve|reject|cancel|reopen|consume|grant|disable|enable|validate|request-changes|"
                        r"reanalyze|accept|approve-result|confirm|prepare|requeue)$")
POST_ALLOWLIST = {
    "{org}/engineering/repositories": "natural-key unique constraint answers a duplicate with 409 repository_name_exists "
                                      "(GAP: no Idempotency-Key; adding a required header would break clients)",
    "{org}/ai-models/approve": "upsert by (provider, model): replay converges on the same row",
    "{org}/knowledge/public-query": "read-like query POST; replay is gated by the prepare/confirm token and is egress-audited",
    "{org}/knowledge/retrieve": "read-like retrieval POST; egress-audited, creates no resource",
}


def short(path):
    return path.replace(ORG, "{org}")


def test_state_creating_posts_use_the_shared_idempotency_key():
    covered, allowed = [], []
    for r in v1_routes():
        if "POST" not in r.methods:
            continue
        has_header = any(p.alias == "Idempotency-Key" for p in r.dependant.header_params)
        key = short(r.path)
        if has_header:
            covered.append(key)
        elif TRANSITION.search(r.path) or key in POST_ALLOWLIST or "/ai-models/disable" in key:
            allowed.append(key)
        else:
            pytest.fail(f"POST {r.path} neither takes Idempotency-Key nor is allowlisted with a reason")
    assert {"{org}/tasks", "{org}/approvals", "{org}/agent-executions", "{org}/engineering/requests",
            "{org}/engineering/tasks/{task_id}/execution-requests", "{org}/engineering/tasks/{task_id}/executions",
            "/api/v1/platform/outbox/dead-letters/{event_id}/requeue"} <= set(covered)
    assert set(POST_ALLOWLIST) <= set(allowed), "stale allowlist entry"


def test_idempotency_check_exists_in_one_place():
    for path in Path(inspect.getsourcefile(api_contracts)).parent.glob("*.py"):
        if path.name == "api_contracts.py":
            continue
        text = path.read_text(encoding="utf-8")
        assert "idempotency_key_required" not in text, path.name
        assert "idempotency_key_invalid" not in text, path.name


def test_shared_idempotency_key_contract():
    with pytest.raises(ProblemError) as e:
        api_contracts.validate_idempotency_key(None)
    assert (e.value.status_code, e.value.code) == (428, "idempotency_key_required")
    for bad in ("short", "has space in it", "x" * 201, "ünicode-key-123"):
        with pytest.raises(ProblemError) as e:
            api_contracts.validate_idempotency_key(bad)
        assert (e.value.status_code, e.value.code) == (400, "idempotency_key_invalid")
    assert api_contracts.validate_idempotency_key("a" * 8) == "a" * 8
    assert api_contracts.validate_idempotency_key("A.b_c:d-1234") == "A.b_c:d-1234"
    assert api_contracts.validate_optional_idempotency_key("abcdefgh") == "abcdefgh"


# (d) pagination: one opaque cursor contract
CURSOR_GAPS = {
    "{org}/approvals": "GAP: the opaque cursor hides an OFFSET (encode_cursor(after + limit)); stable only while rows are not "
                       "inserted before the page. Kept: changing it needs a (created_at, id) keyset and re-pointing live clients",
}


LIMIT_WITHOUT_CURSOR = {
    "{org}/tasks/{task_id}/events": "seq-polling timeline (after_seq / next_after_seq, Phase 4+5), not a keyset list; kept for clients",
    "{org}/ai-usage": "aggregated per-period summary; `limit` caps the number of groups, there is no row stream to page",
}


def test_paginated_lists_share_the_opaque_cursor_contract(env, monkeypatch):
    client, ids, h, Session = env
    from sqlalchemy import select
    from app.config import settings
    from app.models import User
    with Session() as db:
        owner = db.execute(select(User.id).where(User.email == "owner_a@t.local")).scalar_one()
    monkeypatch.setattr(settings, "aurora_platform_operator_user_ids", str(owner))     # the platform list needs an operator
    lists = [r for r in v1_routes() if "GET" in r.methods and any(p.name == "cursor" for p in r.dependant.query_params)]
    assert len(lists) >= 7
    for r in v1_routes():                                   # every list with `limit` must be cursor-paged (or justified)
        if "GET" in r.methods and any(p.name == "limit" for p in r.dependant.query_params):
            if short(r.path) in LIMIT_WITHOUT_CURSOR:
                continue
            assert any(p.name == "cursor" for p in r.dependant.query_params), r.path
    for r in lists:
        cursor = next(p for p in r.dependant.query_params if p.name == "cursor")
        assert cursor.field_info.annotation in (str, str | None), (r.path, cursor.field_info.annotation)
        path = r.path.replace("{organization_id}", str(ids["a"]))
        who = h["owner_a"]
        bad = client.get(path, params={"cursor": "!!not-a-cursor!!"}, headers=who)
        assert bad.status_code == 400 and bad.json()["code"] == "invalid_cursor", (r.path, bad.status_code, bad.text)
        assert bad.headers["content-type"].startswith(PROBLEM)
    assert set(CURSOR_GAPS) <= {short(r.path) for r in lists}


def test_cursor_helpers_roundtrip_and_egress_audit_stays_backward_compatible():
    assert api_contracts.decode_cursor(api_contracts.encode_cursor(42)) == 42
    assert api_contracts.decode_int_cursor_compat("17") == 17                     # legacy raw integer still accepted
    assert api_contracts.decode_int_cursor_compat(api_contracts.encode_cursor(17)) == 17
    assert api_contracts.decode_int_cursor_compat(None) is None
    for bad in ("0", "2147483648", "zz!", "e30"):
        with pytest.raises(ProblemError) as e:
            api_contracts.decode_int_cursor_compat(bad)
        assert e.value.code == "invalid_cursor"
    from datetime import datetime
    c = api_contracts.encode_time_cursor(datetime(2026, 1, 2, 3, 4, 5), "00000000-0000-0000-0000-000000000009")
    assert api_contracts.decode_time_cursor(c) == (datetime(2026, 1, 2, 3, 4, 5), "00000000-0000-0000-0000-000000000009")


# center capability manifest
def test_center_manifest_lists_only_real_things():
    m = center_manifest
    assert {c.key for c in m.CENTERS} == {"software_engineering", "ai_governance", "command_center", "plm", "software_factory"}
    assert not set(m.ABSENT_CENTERS) & set(m.CENTERS_BY_KEY)
    assert {c.status for c in m.CENTERS} <= {"real", "partial"}
    assert m.CENTERS_BY_KEY["software_engineering"].status == "real" and m.CENTERS_BY_KEY["ai_governance"].status == "real"
    routes = v1_routes()
    perms = {permission_of(r) for r in routes} - {None}
    for c in m.CENTERS:
        for prefix in c.route_prefixes:
            assert any(r.path == prefix or r.path.startswith(prefix + "/") for r in routes), (c.key, prefix)
        assert set(c.permissions) <= perms, (c.key, set(c.permissions) - perms)
        for ev in c.event_types:
            assert ev in CONTRACTS, (c.key, ev)
        if c.status == "partial" and not c.route_prefixes:
            assert c.legacy_prefixes
    # every /api/v1 route belongs to exactly the centers' prefixes (no unowned surface)
    prefixes = [p for c in m.CENTERS for p in c.route_prefixes]
    unowned = [r.path for r in routes if not any(r.path == p or r.path.startswith(p + "/") for p in prefixes)]
    assert unowned == [], unowned
