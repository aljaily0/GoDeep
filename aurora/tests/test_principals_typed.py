import dataclasses

import pytest

from aurora.principals import Principal, is_agent_principal, normalize_principal


def test_principal_is_immutable_and_validated():
    p = Principal("user", "42", "7")
    assert str(p) == "user:42" and p.tenant_id == "7"
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.kind = "agent"
    for bad in (("robot", "1"), ("user", ""), ("user", " 1"), ("user", "a:b"), ("user", "x\u200b")):
        with pytest.raises(ValueError):
            Principal(*bad)
    with pytest.raises(ValueError):
        Principal("user", "1", "  ")


def test_typed_agent_detection_and_backward_compat():
    assert is_agent_principal(Principal("agent", "requirements"))
    assert not is_agent_principal(Principal("user", "5", "1"))
    assert not is_agent_principal(Principal("service", "relay"))
    # a user whose id equals a known agent id is still treated as that agent (fail closed)
    assert is_agent_principal(Principal("user", "requirements"), ["requirements"])
    # string behaviour unchanged
    assert is_agent_principal("Agent:x") and is_agent_principal("") and is_agent_principal(None)
    assert not is_agent_principal("user:5")
    assert normalize_principal(Principal("user", "Bob")) == "user:bob"


def test_kind_is_not_inferred_from_id():
    assert str(Principal("user", "agent-smith")) == "user:agent-smith"
    assert not is_agent_principal(Principal("user", "agent-smith"))


@pytest.mark.parametrize("spoof", ["agent͏:x", "agent⠀:x", "agentㅤ:x", "age️nt:x",
                                   "ágent:x", "agent\u200b:x", "agentᅟ:x"])
def test_invisible_characters_do_not_evade_agent_detection(spoof):
    assert is_agent_principal(spoof)
    assert normalize_principal(spoof) == "agent:x"


def test_invisible_characters_do_not_make_principals_distinct():
    assert normalize_principal("alice͏") == normalize_principal("alice")
    assert normalize_principal("alㅤice") == normalize_principal("alice")
