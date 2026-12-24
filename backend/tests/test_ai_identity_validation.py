"""Identity fields (provider ids, model ids, operator ids, hosts) are validated against a strict ASCII allow-list and REJECTED when
they contain look-alikes, fullwidth, invisible or bidi characters, or a trailing newline: they are never normalised into another
identity. Confusable spellings of a private organization / repository / project name are denied at the egress firewall.
NO network; synthetic data only."""
import pytest
from sqlalchemy import select

from app import ai_governance_api as gov
from app.config import ai_gateway_config_problems, settings
from app.models import AIEgressAudit, AIPlatformProviderEvent, AIProviderGlobalControl, AIPublicQueryConfirmation, Company
from tests.test_ai_governance import (APPROVE, GOOD_QUERY, POL, gv, generic, prepare, put_policy, ready)  # noqa: F401
from tests.test_ai_provider_controls import (PLAT, PRV, confirm, no_calls, operators, plat,  # noqa: F401
                                             _clean_global_state, rows)
from tests.test_enterprise_core import env  # noqa: F401  (fixture used by gv)
from tests.test_legacy_software_rls_increment7 import sw  # noqa: F401  (fixture used by gv)

CYR_E = "g\u0435mini"                      # Cyrillic e
BAD_PROVIDER_IDS = [CYR_E, "gemin\u0131", "\uff47\uff45\uff4d\uff49\uff4e\uff49", "gemini\u200b", "gem\u200dini", "\u202egemini",
                    "Gemini", "gemini%0A", "gemini ", "g\u00e9mini", "gemini\u3164"]
BAD_MODEL_IDS = ["gemini-m\u043edel", "gemini-model\n", "gemini-model\u200b", "\uff47emini-model", "gemini-model\u202e", " gemini-model",
                 "gemini-m\u00f6del"]


@pytest.mark.parametrize("pid", BAD_PROVIDER_IDS)
def test_platform_route_rejects_non_ascii_or_malformed_provider_ids_before_anything_is_stored(gv, pid):
    ready(gv)
    operators(gv, "manager_a")
    for who in ("manager_a", "owner_a"):                                 # operator and non-operator alike: 422, nothing recorded
        for action in ("disable", "enable"):
            r = plat(gv, who, action, pid=pid)
            assert r.status_code in (404, 422), (ascii(pid), r.status_code)
            assert r.status_code == 422 or pid.endswith(("%0A", " ")), ascii(pid)
    db = gv.Session()
    assert db.execute(select(AIProviderGlobalControl)).first() is None
    stored = [e.provider_id for e in db.execute(select(AIPlatformProviderEvent)).scalars()]
    db.close()
    assert all(s.isascii() and s == s.strip() for s in stored), stored


def test_platform_route_with_the_exact_id_still_works_and_cyrillic_lookalike_does_not_alias_it(gv):
    ready(gv)
    operators(gv, "manager_a")
    assert plat(gv, "manager_a", "disable", pid=CYR_E).status_code == 422
    assert plat(gv, "manager_a", "disable").status_code == 200
    db = gv.Session()
    assert [r.provider_id for r in db.execute(select(AIProviderGlobalControl)).scalars()] == ["gemini"]
    db.close()


@pytest.mark.parametrize("pid", BAD_PROVIDER_IDS)
def test_tenant_provider_route_and_model_decision_reject_lookalike_provider_ids(gv, pid):
    ready(gv)
    r = gv.client.post(PRV.format(gv.ids["a"]) + f"/{pid}/disable", json={"reason": "tenant decision"}, headers=gv.h["owner_a"])
    assert r.status_code in (404, 422)
    r = gv.client.post(APPROVE.format(gv.ids["a"]), json={"provider_id": pid, "model_id": "gemini-model", "note": "t"},
                       headers=gv.h["owner_a"])
    assert r.status_code == 422


@pytest.mark.parametrize("mid", BAD_MODEL_IDS)
def test_model_decision_rejects_lookalike_and_invisible_model_ids(gv, mid):
    ready(gv)
    r = gv.client.post(APPROVE.format(gv.ids["a"]), json={"provider_id": "gemini", "model_id": mid, "note": "t"}, headers=gv.h["owner_a"])
    assert r.status_code == 422, ascii(mid)


@pytest.mark.parametrize("field,value", [("provider", CYR_E), ("provider", "gemini\u200b"), ("provider", "gemini\n"),
                                         ("model", "gemini-m\u043edel"), ("model", "gemini-model\n"), ("model", "gemini-model\u200d")])
def test_confirm_rejects_lookalike_destinations_without_burning_the_confirmation(gv, field, value):
    ready(gv)
    p = prepare(gv, generic()).json()
    assert confirm(gv, p, **{field: value}).status_code == 422
    no_calls(gv)
    assert rows(gv, AIPublicQueryConfirmation)[0].used_at is None                # validation failure is not a burn
    assert confirm(gv, p).status_code == 200 and len(gv.ext.calls) == 1


@pytest.mark.parametrize("bad", [CYR_E, "gemini\u200b", "Gemini", "gemini\n"])
def test_egress_policy_allowed_providers_must_be_exact_registered_ids(gv, bad):
    ready(gv)
    r = gv.client.put(POL.format(gv.ids["a"]), headers=gv.h["owner_a"], json={
        "enabled": True, "allowed_categories": ["official_docs"], "max_query_chars": 200, "allowed_providers": [bad],
        "allowed_url_hosts": [], "private_terms": [], "retrieval_enabled": False, "retrieval_sources": []})
    assert r.status_code in (404, 422), r.text


@pytest.mark.parametrize("host", ["docs.python.org\n", "d\u043ecs.python.org", "docs.python.org\u200b", "\uff44ocs.python.org",
                                  "DOCS.python.org", "docs.python.org."])
def test_url_hosts_and_retrieval_source_hosts_are_strict_ascii_and_reject_lookalikes(gv, host):
    ready(gv)
    base = {"enabled": True, "allowed_categories": ["official_docs"], "max_query_chars": 200, "allowed_providers": ["gemini"],
            "allowed_url_hosts": [], "private_terms": [], "retrieval_enabled": True, "retrieval_sources": []}
    r = gv.client.put(POL.format(gv.ids["a"]), headers=gv.h["owner_a"], json={**base, "allowed_url_hosts": [host]})
    assert r.status_code == 422, ascii(host)
    src = {"kind": "docs", "host": host, "path_prefixes": [], "ports": []}
    r = gv.client.put(POL.format(gv.ids["a"]), headers=gv.h["owner_a"], json={**base, "retrieval_sources": [src]})
    assert r.status_code == 422, ascii(host)
    ok = gv.client.put(POL.format(gv.ids["a"]), headers=gv.h["owner_a"], json={
        **base, "allowed_url_hosts": ["docs.python.org"], "retrieval_sources": [{**src, "host": "docs.python.org"}]})
    assert ok.status_code == 200, ok.text


@pytest.mark.parametrize("raw", ["\uff11", "\u0661", "\u00b2", "1,\uff12", "\u0661\u0662"])
def test_platform_operator_ids_are_ascii_digits_only_no_fullwidth_or_other_script_digits(gv, raw):
    gv.mp.setattr(settings, "aurora_platform_operator_user_ids", raw)
    assert gov.platform_operator_ids() == frozenset()                           # no ValueError, no impersonation of user 1
    assert gov.is_platform_operator(type("U", (), {"id": 1, "is_active": True})()) is False
    gv.mp.setattr(settings, "aurora_platform_operator_user_ids", "1,2")
    assert gov.platform_operator_ids() == frozenset({1, 2})


def test_operator_id_config_validation_rejects_non_ascii_digits(gv):
    gv.mp.setattr(settings, "aurora_platform_operator_user_ids", "\uff11")
    assert any("AURORA_PLATFORM_OPERATOR_USER_IDS" in p for p in ai_gateway_config_problems(settings))
    gv.mp.setattr(settings, "aurora_platform_operator_user_ids", "1")
    assert not any("AURORA_PLATFORM_OPERATOR_USER_IDS" in p for p in ai_gateway_config_problems(settings))


# ------------------------------------------------------------------------------------ confusable private names, end to end
@pytest.mark.parametrize("spelling", [
    "Qu\u043ekk\u0430 Ledger",                   # Cyrillic o and a inside the name
    "Quokka\u200b Ledger",                       # zero-width space
    "\uff31uokka Ledger",                        # fullwidth Q
    "Quokka\u202e Ledger",                       # RTL override
    "quokka_ledger",
])
def test_confusable_spellings_of_the_organization_name_are_denied_at_prepare(gv, spelling):
    db = gv.Session()
    org = db.get(Company, gv.ids["a"])
    org.name = "Quokka Ledger"                   # the organization name is an automatic private term
    db.commit()
    db.close()
    ready(gv)
    r = prepare(gv, generic(f"How do I add pagination to the {spelling} service?"))
    assert r.status_code == 403 and r.json()["code"] == "egress_denied", (ascii(spelling), r.text[:200])
    assert rows(gv, AIPublicQueryConfirmation) == []
    no_calls(gv)
    assert prepare(gv, generic()).status_code == 200                                # an unrelated query still works


def test_confusable_policy_private_term_and_clean_arabic_query(gv):
    ready(gv)
    put_policy(gv, private_terms=["Zorblax", "\u0645\u0634\u0631\u0648\u0639 \u0627\u0644\u0623\u0645\u0644"])
    for q in ("Z\u043erbl\u0430x pagination in FastAPI", "Zorb\u200dlax pagination in FastAPI",
              "\u0645\u0634\u0631\u0648\u0639 \u0627\u0644\u0627\u0645\u0644 FastAPI pagination"):
        r = prepare(gv, generic(q))
        assert r.status_code == 403 and r.json()["code"] == "egress_denied", ascii(q)
    ok = prepare(gv, generic("\u0643\u064a\u0641 \u0623\u0636\u064a\u0641 \u062a\u0631\u0642\u064a\u0645 \u0627\u0644\u0635\u0641\u062d\u0627\u062a \u0641\u064a FastAPI"))
    assert ok.status_code == 200, ok.text                                           # ordinary Arabic is not denied
    audit = [a for a in rows(gv, AIEgressAudit) if a.decision == "denied"]
    assert audit and all("Z\u043erbl" not in (a.normalized_query or "") for a in audit)
    no_calls(gv)
