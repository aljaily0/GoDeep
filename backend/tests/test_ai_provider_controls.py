"""Governance decisions: (1) global provider control is Platform-Operator only, tenant control is tenant-scoped;
(2) every public-knowledge query needs an explicit per-query confirmation bound to the exact query + destination.

Runs on in-memory SQLite (the `env` fixture also has a PostgreSQL parameter that the canonical command deselects). NO network:
providers are the in-process fakes of test_ai_governance (they record every call). All data is synthetic.
"""
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from aurora.ai_gateway.egress import PUBLIC_SYSTEM_PROMPT

from app import ai_gateway_service as svc
from app import ai_governance_api as gov
from app.config import settings
from app.models import (AIEgressAudit, AIPlatformProviderEvent, AIProviderGlobalControl, AIProviderTenantControl,
                        AIPublicQueryConfirmation, EnterpriseAuditEvent, User)
from tests.test_ai_governance import (GOOD_QUERY, PQ, PRV, PRIVATE_TERM, FakeAdapter, approve, everything_stored,  # noqa: F401
                                      generic, gv, prepare, pq, put_policy, ready, tenant_ai_policy)
from tests.test_enterprise_core import env  # noqa: F401  (fixture used by gv)
from tests.test_legacy_software_rls_increment7 import sw  # noqa: F401  (fixture used by gv)

PLAT = "/api/v1/platform/ai-providers"


def uid(g, name):
    db = g.Session()
    try:
        return db.execute(select(User.id).where(User.email == f"{name}@t.local")).scalar_one()
    finally:
        db.close()


def operators(g, *names):
    g.mp.setattr(settings, "aurora_platform_operator_user_ids", ",".join(str(uid(g, n)) for n in names))


def plat(g, who, action, pid="gemini", reason="incident response"):
    body = {} if reason is None else {"reason": reason}
    return g.client.post(f"{PLAT}/{pid}/{action}", json=body, headers=g.h[who])


def tenant_switch(g, who, action, org=None, pid="gemini", reason="tenant decision"):
    return g.client.post(PRV.format(org or g.ids["a"]) + f"/{pid}/{action}", json={"reason": reason}, headers=g.h[who])


def ready_b(g):
    b = g.ids["b"]
    tenant_ai_policy(g, org=b, who="owner_b")
    put_policy(g, who="owner_b", org=b)
    assert approve(g, "gemini", who="owner_b", org=b).status_code == 200


@pytest.fixture(autouse=True)
def _clean_global_state(gv):  # noqa: F811
    """The global switch is a durable table + a process registry; both start clean for every test."""
    gv.mp.setattr(settings, "aurora_platform_operator_user_ids", "")
    yield
    svc.get_health_registry().reset("gemini")


# ====================================================================================== decision 1: provider control
def test_tenant_owner_cannot_use_the_platform_route_and_denied_attempts_are_recorded(gv):
    ready(gv)
    assert plat(gv, "owner_a", "disable").status_code == 403                 # nobody is an operator (empty list)
    operators(gv, "manager_a")
    for who in ("owner_a", "admin_a", "owner_b", "viewer_a"):                # tenant roles grant nothing at platform level
        r = plat(gv, who, "disable")
        assert r.status_code == 403 and r.json()["code"] == "platform_operator_required", who
        assert plat(gv, who, "enable").status_code == 403
        assert gv.client.get(PLAT, headers=gv.h[who]).status_code == 403
    assert gv.client.post(f"{PLAT}/gemini/disable", json={"reason": "no auth"}).status_code == 401
    assert svc.get_health_registry().state("gemini").state.value == "AVAILABLE"
    db = gv.Session()
    assert db.get(AIProviderGlobalControl, "gemini") is None
    denied = db.execute(select(AIPlatformProviderEvent).where(AIPlatformProviderEvent.outcome == "denied")).scalars().all()
    assert len(denied) >= 5 and all(e.actor_role == "non_operator" and e.new_state is None for e in denied)
    assert {e.actor_user_id for e in denied} >= {uid(gv, "owner_a"), uid(gv, "owner_b")}
    db.close()
    assert pq(gv, generic()).status_code == 200                              # routing untouched


@pytest.mark.parametrize("raw", ["", "   ", ",,", "abc", "0", "-5", "{owner},abc", "{owner};{owner}", "1.5", "{owner},-1"])
def test_platform_route_fails_closed_with_an_empty_or_unparsable_operator_list(gv, raw):
    ready(gv)
    gv.mp.setattr(settings, "aurora_platform_operator_user_ids", raw.format(owner=uid(gv, "owner_a")))
    assert gov.platform_operator_ids() == frozenset()
    assert plat(gv, "owner_a", "disable").status_code == 403
    assert plat(gv, "manager_a", "disable").status_code == 403
    assert gv.client.get(PLAT, headers=gv.h["owner_a"]).status_code == 403
    assert svc.get_health_registry().state("gemini").state.value == "AVAILABLE"
    assert pq(gv, generic()).status_code == 200


def test_platform_operator_globally_disables_and_enables_with_a_complete_audit_row(gv):
    ready(gv)
    operators(gv, "manager_a")
    assert plat(gv, "manager_a", "disable", reason=None).status_code == 422          # a reason is mandatory
    assert plat(gv, "manager_a", "disable", reason="  ").status_code == 422
    assert plat(gv, "manager_a", "disable", pid="nope").status_code == 404
    r = plat(gv, "manager_a", "disable", reason="vendor incident 42")
    assert r.status_code == 200 and r.json() == {"provider_id": "gemini", "scope": "platform", "previous_state": "enabled",
                                                 "global_state": "disabled", "reason": "vendor incident 42"}
    assert svc.get_health_registry().state("gemini").state.value == "DISABLED"
    lst = gv.client.get(PLAT, headers=gv.h["manager_a"]).json()["providers"]
    assert {p["provider_id"]: p["global_state"] for p in lst} == {"gemini": "disabled", "local": "enabled"}
    assert plat(gv, "manager_a", "enable", reason="resolved").json()["previous_state"] == "disabled"
    db = gv.Session()
    ev = db.execute(select(AIPlatformProviderEvent).where(AIPlatformProviderEvent.outcome == "applied")
                    .order_by(AIPlatformProviderEvent.id)).scalars().all()
    assert [(e.previous_state, e.new_state, e.reason) for e in ev] == [("enabled", "disabled", "vendor incident 42"),
                                                                       ("disabled", "enabled", "resolved")]
    e = ev[0]
    assert e.actor_user_id == uid(gv, "manager_a") and e.actor_role == "platform_operator" and e.scope == "platform"
    assert e.provider_id == "gemini" and e.created_at is not None and e.correlation_id
    db.close()


def test_a_global_disable_blocks_every_tenant_and_no_tenant_action_can_lift_it(gv):
    ready(gv)
    ready_b(gv)
    operators(gv, "manager_a")
    assert plat(gv, "manager_a", "disable").status_code == 200
    for who, org in (("owner_a", gv.ids["a"]), ("owner_b", gv.ids["b"])):
        assert pq(gv, generic(), who=who, org=org).status_code == 403
    # the tenant owner re-enables (and disables+enables) in its own tenant: the global disable still wins
    r = tenant_switch(gv, "owner_a", "enable")
    assert r.status_code == 200 and r.json()["tenant_state"] == "enabled" and r.json()["global_state"] == "disabled"
    assert r.json()["effective_state"] == "disabled"
    assert tenant_switch(gv, "owner_a", "disable").status_code == 200 and tenant_switch(gv, "owner_a", "enable").status_code == 200
    assert pq(gv, generic()).status_code == 403
    pv = {p["provider_id"]: p for p in gv.client.get(PRV.format(gv.ids["a"]), headers=gv.h["owner_a"]).json()["providers"]}
    assert pv["gemini"]["global"]["state"] == "disabled" and pv["gemini"]["tenant"]["state"] == "enabled"
    assert pv["gemini"]["effective_state"] == "disabled" and pv["gemini"]["health"]["state"] == "DISABLED"
    assert gv.ext.calls == []
    # a worker whose in-memory registry was reset (restart / another worker) still honours the durable global disable
    svc.get_health_registry().reset("gemini")
    assert pq(gv, generic()).status_code == 403 and gv.ext.calls == []
    assert plat(gv, "manager_a", "enable", reason="resolved").status_code == 200
    assert pq(gv, generic()).status_code == 200 and len(gv.ext.calls) == 1


def test_a_tenant_disable_affects_only_that_tenant_and_never_the_global_state(gv):
    a, b = gv.ids["a"], gv.ids["b"]
    ready(gv)
    ready_b(gv)
    r = tenant_switch(gv, "owner_a", "disable", reason="contract review")
    assert r.status_code == 200 and r.json()["scope"] == "tenant" and r.json()["tenant_state"] == "disabled"
    assert r.json()["global_state"] == "enabled" and r.json()["effective_state"] == "disabled"
    assert svc.get_health_registry().state("gemini").state.value == "AVAILABLE"
    db = gv.Session()
    assert db.get(AIProviderGlobalControl, "gemini") is None and db.get(AIProviderTenantControl, (b, "gemini")) is None
    db.close()
    assert pq(gv, generic()).status_code == 403 and gv.ext.calls == []                  # A is blocked ...
    assert pq(gv, generic(), who="owner_b", org=b).status_code == 200 and len(gv.ext.calls) == 1   # ... B still routes
    pb = {p["provider_id"]: p for p in gv.client.get(PRV.format(b), headers=gv.h["owner_b"]).json()["providers"]}
    assert pb["gemini"]["tenant"]["state"] == "enabled" and pb["gemini"]["effective_state"] == "enabled"
    tenant_switch(gv, "owner_a", "enable", reason="contract signed")
    assert pq(gv, generic()).status_code == 200


def test_tenant_provider_audit_event_records_actor_role_scope_states_reason_and_correlation(gv):
    a = gv.ids["a"]
    ready(gv)
    assert tenant_switch(gv, "owner_a", "disable", reason="audit me").status_code == 200
    assert tenant_switch(gv, "owner_a", "enable", reason="audit me again").status_code == 200
    db = gv.Session()
    evs = db.execute(select(EnterpriseAuditEvent).where(EnterpriseAuditEvent.organization_id == a,
                                                        EnterpriseAuditEvent.action.like("ai.provider.%"))
                     .order_by(EnterpriseAuditEvent.seq)).scalars().all()
    db.close()
    assert [e.action for e in evs] == ["ai.provider.disabled", "ai.provider.enabled"]
    d = json.loads(evs[0].details)
    assert d["actor_user_id"] == uid(gv, "owner_a") and d["role"] == "owner" and d["scope"] == "tenant"
    assert d["provider_id"] == "gemini" and d["previous_state"] == "enabled" and d["new_state"] == "disabled"
    assert d["reason"] == "audit me" and d["organization_id"] == a and d["at"]
    assert evs[0].actor_user_id == d["actor_user_id"] and evs[0].occurred_at is not None
    assert evs[0].correlation_id and d["correlation_id"] == evs[0].correlation_id
    assert json.loads(evs[1].details)["previous_state"] == "disabled"


def test_provider_control_requires_a_reason_and_security_manage_and_stays_inside_the_tenant(gv):
    a, b = gv.ids["a"], gv.ids["b"]
    ready(gv)
    assert gv.client.post(PRV.format(a) + "/gemini/disable", json={}, headers=gv.h["owner_a"]).status_code == 422
    assert gv.client.post(PRV.format(a) + "/gemini/disable", json={"reason": "x", "scope": "platform"},
                          headers=gv.h["owner_a"]).status_code == 422                    # no scope escalation through the body
    assert tenant_switch(gv, "admin_a", "disable").status_code == 403                    # admin lacks security.manage
    # cross-tenant: B's owner addressing A's route is a 404 and changes nothing
    assert tenant_switch(gv, "owner_b", "disable", org=a).status_code == 404
    assert tenant_switch(gv, "owner_a", "disable", org=b).status_code == 404
    db = gv.Session()
    assert db.query(AIProviderTenantControl).count() == 0
    db.close()
    assert pq(gv, generic()).status_code == 200


def test_unreadable_provider_control_state_fails_closed(gv):
    ready(gv)
    gv.mp.setattr(svc, "AIProviderGlobalControl", None)                                   # any read error
    assert pq(gv, generic()).status_code == 403 and gv.ext.calls == [] and gv.loc.calls == []


# ================================================================================ decision 2: per-query confirmation
def confirm(g, prep, who="operator_a", org=None, **over):
    body = {"confirmation_id": prep["confirmation_id"], "query": prep["outbound_query"],
            "provider": prep["destination"]["provider"], "model": prep["destination"]["model"]}
    body.update(over)
    return g.client.post(PQ.format(org or g.ids["a"]) + "/confirm", json=body, headers=g.h[who])


def no_calls(g):
    assert g.ext.calls == [] and g.loc.calls == []


def rows(g, model, **kw):
    db = g.Session()
    try:
        return list(db.execute(select(model).filter_by(**kw)).scalars())
    finally:
        db.close()


def test_prepare_shows_the_exact_query_and_destination_and_transmits_nothing(gv):
    ready(gv)
    for path in ("", "/prepare"):                      # the legacy one-shot path now only prepares
        r = gv.client.post(PQ.format(gv.ids["a"]) + path, json=generic(f"  {GOOD_QUERY}  "), headers=gv.h["operator_a"])
        assert r.status_code == 200, r.text
        p = r.json()
        assert p["decision"] == "confirmation_required" and p["transmitted"] is False and "answer" not in p
        assert p["outbound_query"] == GOOD_QUERY and p["category"] == "official_docs"          # the exact NORMALIZED text
        assert p["destination"]["provider"] == "gemini" and p["destination"]["model"] == "gemini-model"
        assert p["destination"]["location"] == "external" and p["leaves_local_environment"] is True
        assert "leave the local AURORA environment" in p["notice"] and p["ttl_seconds"] == gov.CONFIRMATION_TTL_SECONDS
    no_calls(gv)
    stored = rows(gv, AIPublicQueryConfirmation)
    assert len(stored) == 2 and all(c.used_at is None and c.normalized_query == GOOD_QUERY for c in stored)
    assert [r.decision for r in rows(gv, AIEgressAudit)] == ["confirmation_created"] * 2


def test_confirm_transmits_exactly_the_confirmed_query_once_and_the_confirmation_is_single_use(gv):
    ready(gv)
    p = prepare(gv, generic()).json()
    no_calls(gv)
    r = confirm(gv, p)
    assert r.status_code == 200 and r.json()["decision"] == "allowed" and r.json()["provider"] == "gemini"
    assert len(gv.ext.calls) == 1 and gv.loc.calls == []
    call = gv.ext.calls[0]
    assert [m.content for m in call.messages] == [PUBLIC_SYSTEM_PROMPT, GOOD_QUERY]          # nothing else leaves
    again = confirm(gv, p)                                                                   # replay
    assert again.status_code == 403 and again.json()["code"] == "confirmation_invalid"
    assert again.json()["reasons"] == ["confirmation_already_used"] and len(gv.ext.calls) == 1
    c = rows(gv, AIPublicQueryConfirmation)[0]
    assert c.used_at is not None and c.outcome == "transmitted"
    decisions = [r.decision for r in rows(gv, AIEgressAudit)]
    assert decisions.count("confirmation_created") == 1 and "confirmation_confirmed" in decisions \
        and "confirmation_rejected" in decisions and "allowed" in decisions
    db = gv.Session()
    actions = [e.action for e in db.query(EnterpriseAuditEvent).filter_by(organization_id=gv.ids["a"])]
    db.close()
    assert {"ai.public_query.confirmation_created", "ai.public_query.confirmed", "ai.public_query.transmitted",
            "ai.public_query.confirmation_rejected"} <= set(actions)


@pytest.mark.parametrize("case", ["query_text", "query_case", "query_suffix", "provider", "model", "unknown_id", "other_user",
                                  "expired", "other_tenant"])
def test_any_change_or_misuse_invalidates_the_confirmation_and_nothing_is_sent(gv, case):
    ready(gv)
    p = prepare(gv, generic()).json()
    who, org, over = "operator_a", None, {}
    if case == "query_text":
        over = {"query": "How do I add sorting to a FastAPI endpoint?"}
    elif case == "query_case":
        over = {"query": GOOD_QUERY.upper()}
    elif case == "query_suffix":
        over = {"query": GOOD_QUERY + " "}
    elif case == "provider":
        over = {"provider": "local"}
    elif case == "model":
        over = {"model": "gemini-model-2"}
    elif case == "unknown_id":
        over = {"confirmation_id": "00000000-0000-4000-8000-000000000000"}
    elif case == "other_user":
        who = "owner_a"
    elif case == "other_tenant":
        who, org = "owner_b", gv.ids["b"]
    elif case == "expired":
        db = gv.Session()
        c = db.get(AIPublicQueryConfirmation, p["confirmation_id"])
        c.expires_at = c.expires_at - timedelta(seconds=gov.CONFIRMATION_TTL_SECONDS + 5)
        db.commit()
        db.close()
    r = confirm(gv, p, who=who, org=org, **over)
    assert r.status_code in (403, 404), r.text
    if r.status_code == 403:
        assert r.json()["code"] in ("confirmation_invalid", "permission_denied")
    no_calls(gv)
    ok = confirm(gv, p)                                    # the ORIGINAL user with the exact original binding
    if case in ("other_user", "other_tenant", "unknown_id"):
        assert ok.status_code == 200 and len(gv.ext.calls) == 1        # someone else's attempt neither consumes nor burns it
    else:
        assert ok.status_code == 403 and len(gv.ext.calls) == 0        # a changed query/destination (or expiry) burned it


def test_a_malformed_confirmation_id_is_rejected_by_validation(gv):
    ready(gv)
    p = prepare(gv, generic()).json()
    assert confirm(gv, p, confirmation_id="not-a-uuid").status_code == 422
    no_calls(gv)


def test_a_confirmation_for_one_query_never_authorizes_another(gv):
    ready(gv)
    p1 = prepare(gv, generic()).json()
    p2 = prepare(gv, generic("What is the recommended way to structure a FastAPI project?")).json()
    assert confirm(gv, p1, query=p2["outbound_query"]).status_code == 403
    assert confirm(gv, p2, query=p1["outbound_query"]).status_code == 403
    no_calls(gv)
    assert confirm(gv, p1).status_code == 403            # p1 was burned by the mismatch; a new prepare is required
    assert confirm(gv, prepare(gv, generic()).json()).status_code == 200 and len(gv.ext.calls) == 1


def test_the_firewall_still_denies_after_confirmation_when_policy_changed(gv):
    ready(gv)
    p = prepare(gv, generic()).json()
    put_policy(gv, private_terms=[PRIVATE_TERM, "pagination"])        # the tenant now treats the query's content as private
    r = confirm(gv, p)
    assert r.status_code == 403 and r.json()["code"] == "egress_denied"
    no_calls(gv)
    assert rows(gv, AIPublicQueryConfirmation)[0].outcome == "denied:egress_denied"
    p2 = prepare(gv, generic("How do I configure CORS in FastAPI?")).json()
    put_policy(gv, enabled=False)                                     # tenant prohibits external queries entirely
    r2 = confirm(gv, p2)
    assert r2.status_code == 403 and gv.ext.calls == []
    r3 = prepare(gv, generic())
    assert r3.status_code == 403 and r3.json()["code"] == "egress_denied"
    assert len(rows(gv, AIPublicQueryConfirmation)) == 2 and "confirmation_id" not in r3.text


def test_a_denied_prepare_creates_no_confirmation_and_sends_nothing(gv):
    ready(gv)
    for query in (f"{PRIVATE_TERM} internal pagination", "contact me at someone@example.org about pagination"):
        r = prepare(gv, generic(query))
        assert r.status_code == 403 and r.json()["code"] == "egress_denied" and "confirmation_id" not in r.text
    assert rows(gv, AIPublicQueryConfirmation) == []
    no_calls(gv)
    stored = everything_stored(gv.Session)
    assert PRIVATE_TERM not in stored


def test_the_platform_switch_and_the_emergency_stop_apply_to_both_steps(gv):
    a = gv.ids["a"]
    ready(gv)
    p = prepare(gv, generic()).json()
    gv.mp.setattr(settings, "aurora_ai_external_egress_enabled", False)
    assert prepare(gv, generic()).status_code == 503 and confirm(gv, p).status_code == 503
    gv.mp.setattr(settings, "aurora_ai_external_egress_enabled", True)
    assert gv.client.put(f"/api/v1/organizations/{a}/agent-kill-switch", json={"active": True, "reason": "incident"},
                         headers=gv.h["admin_a"]).status_code == 200
    r = confirm(gv, p)
    assert r.status_code == 503 and r.json()["code"] == "kill_switch_active"
    no_calls(gv)


def test_the_confirmed_destination_is_pinned_and_there_is_no_fallback(gv):
    ready(gv)
    p = prepare(gv, generic()).json()
    # tamper with the stored binding so the pinned destination (local, too small for a public answer) differs from what routing
    # would pick: the call must be denied, NOT re-routed to the approved external provider.
    db = gv.Session()
    c = db.get(AIPublicQueryConfirmation, p["confirmation_id"])
    c.provider_id, c.model_id = "local", "local-model"
    db.commit()
    db.close()
    r = confirm(gv, p, provider="local", model="local-model")
    assert r.status_code == 403
    no_calls(gv)
    # the pin itself: only the pinned model is routable, and the firewall refuses any other provider
    db = gv.Session()
    gw = svc.build_gateway(db)
    with svc.pinned_destination("gemini", "gemini-model"), svc._tenant_scope(gw._gov_factory, settings, str(gv.ids["a"])):
        assert gw._model_approved("gemini", "gemini-model") is True
        assert gw._model_approved("local", "local-model") is False
        assert gw._egress.evaluate_call(_call(), category="official_docs",
                                        declared_classification=0, provider_id="local",
                                        tenant_id=str(gv.ids["a"])).reasons == ("destination_not_confirmed",)
    db.close()


def _call():
    from aurora.ai_gateway.contracts import Message, ProviderCall
    return ProviderCall(model_id="m", messages=(Message("system", PUBLIC_SYSTEM_PROMPT, True), Message("user", "q", False)),
                        max_output_tokens=10, timeout_seconds=5.0, request_id="00000000-0000-4000-8000-000000000001",
                        correlation_id="")


def test_private_request_is_normalized_locally_then_confirmed_as_a_generic_query(gv):
    ready(gv)
    r = prepare(gv, {"private_request": f"{PRIVATE_TERM} needs pagination on its billing endpoint"})
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["outbound_query"] == GOOD_QUERY and PRIVATE_TERM not in json.dumps(p)       # the local fake normalizes it
    assert len(gv.loc.calls) == 1 and gv.ext.calls == []                                  # only the LOCAL model saw the original
    assert confirm(gv, p).status_code == 200
    assert len(gv.ext.calls) == 1 and PRIVATE_TERM not in json.dumps([m.content for m in gv.ext.calls[0].messages])


def test_rejected_confirmations_store_hashes_only(gv):
    ready(gv)
    p = prepare(gv, generic()).json()
    altered = "ALTERED-QUERY-MARKER about pagination"
    assert confirm(gv, p, query=altered).status_code == 403
    rej = [r for r in rows(gv, AIEgressAudit) if r.decision == "confirmation_rejected"]
    assert len(rej) == 1 and rej[0].normalized_query is None and rej[0].query_sha256 and rej[0].reasons == '["query_changed"]'
    assert "ALTERED-QUERY-MARKER" not in everything_stored(gv.Session)
