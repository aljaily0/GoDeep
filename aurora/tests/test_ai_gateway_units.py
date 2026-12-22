"""AI Gateway unit tests: JSON-schema validator and governed PromptRegistry approval (Phase 2)."""
from __future__ import annotations

import pytest

from aurora.ai_gateway.validation import SchemaUnsupported, check_schema, validate
from aurora.evals import EvalGate, FakeModel, GoldenCase
from aurora.model_registry import ApprovalDenied, InMemoryPromptStore, PromptRegistry


def test_validator_supported_subset():
    s = {"type": "object", "additionalProperties": False, "required": ["a"], "properties": {
        "a": {"type": "array", "items": {"type": "string", "maxLength": 3}, "maxItems": 2},
        "b": {"type": "number", "minimum": 0, "maximum": 1}, "c": {"enum": ["x", "y"]}}}
    check_schema(s)
    assert validate(s, {"a": ["ab"], "b": 0.5, "c": "x"}) == []
    assert validate(s, {"a": ["abcd"]})
    assert validate(s, {"a": ["a", "b", "c"]})
    assert validate(s, {"a": [], "b": 2})
    assert validate(s, {"a": [], "c": "z"})
    assert validate(s, {"a": [], "zz": 1})
    assert validate(s, {"a": [1]})
    assert validate(s, {"a": [], "b": True})                   # bool is not a number
    assert validate({"type": "integer"}, 1.5) and validate({"type": "integer"}, True)


@pytest.mark.parametrize("bad", [
    {"type": "object", "properties": {}},                                  # additionalProperties missing
    {"type": "string", "pattern": "x"}, {"$ref": "#/x"}, {"oneOf": []}, {"type": "nope"},
    {"type": "object", "properties": {}, "additionalProperties": False, "required": ["q"]},
    "notadict", {"type": "string", "maxLength": -1}, {"enum": []},
])
def test_validator_rejects_unsupported(bad):
    with pytest.raises(SchemaUnsupported):
        check_schema(bad)


def _reg(store=None):
    gate = EvalGate([GoldenCase("x", "ok")], models={"m1": FakeModel({}, default="ok"), "m2": FakeModel({}, default="no")})
    return gate, PromptRegistry(gate, store)


def test_agent_cannot_approve_and_owner_cannot_self_approve():
    gate, reg = _reg()
    v = reg.register("p", "text", "m1", "user:owner", "user:writer")
    rep = gate.evaluate(v)
    for who in ("agent:planner", "Agent:planner", "service:ci", "", "owner", "user:owner", "user:writer", "user:OWNER"):
        with pytest.raises(ApprovalDenied):
            reg.approve("p", 1, who, rep)
    assert reg.get_approved("p") is None
    ok = reg.approve("p", 1, "user:boss", rep)
    assert ok.status == "approved" and ok.approved_by == "user:boss" and ok.approved_at and ok.eval_score == 1.0


def test_approval_requires_passing_sealed_report_for_this_digest():
    gate, reg = _reg()
    v1 = reg.register("p", "text", "m1", "user:o", "user:o")
    bad = reg.register("q", "text", "m2", "user:o", "user:o")
    with pytest.raises(ApprovalDenied):
        reg.approve("p", 1, "user:boss", None)
    with pytest.raises(ApprovalDenied):
        reg.approve("p", 1, "user:boss", gate.evaluate(bad))          # failing / other prompt
    import dataclasses
    with pytest.raises(ApprovalDenied):
        reg.approve("p", 1, "user:boss", dataclasses.replace(gate.evaluate(v1), seal="forged"))


def test_only_approved_versions_usable_and_immutable():
    gate, reg = _reg()
    v1 = reg.register("p", "text", "m1", "user:o", "user:o")
    assert reg.get_approved("p") is None and reg.get_approved("p", 1) is None
    reg.approve("p", 1, "user:boss", gate.evaluate(v1))
    assert reg.get_approved("p").version == 1
    v2 = reg.register("p", "text2", "m1", "user:o", "user:o")
    assert reg.get_approved("p").version == 1 and reg.get_approved("p", 2) is None   # drafts never served
    with pytest.raises(ApprovalDenied):
        reg.amend_draft("p", 1, "user:boss", classification_floor="public")         # approved is immutable
    with pytest.raises(ApprovalDenied):
        reg.approve("p", 1, "user:other", gate.evaluate(v1))                        # cannot re-approve
    with pytest.raises(ApprovalDenied):
        reg.amend_draft("p", 2, "agent:x", classification_floor="restricted")       # agent cannot modify
    with pytest.raises(ApprovalDenied):
        reg.amend_draft("p", 2, "user:boss", text="evil")                           # text is not amendable
    assert reg.amend_draft("p", 2, "user:boss", classification_floor="restricted").classification_floor == "restricted"
    with pytest.raises(AttributeError):
        import dataclasses
        reg.get("p", 1).status = "draft"                                            # frozen
    with pytest.raises(ApprovalDenied):
        reg.retire("p", 1, "agent:x")
    reg.retire("p", 1, "user:boss")
    assert reg.get_approved("p") is None
    assert v2.digest != v1.digest


def test_prompt_store_persistence_roundtrip_and_validation():
    gate, reg = _reg(InMemoryPromptStore())
    store = reg._store
    v = reg.register("p", "text", "m1", "user:o", "user:o", classification_floor="internal")
    reg.approve("p", 1, "user:boss", gate.evaluate(v))
    reg2 = PromptRegistry(gate, store)
    assert reg2.get_approved("p").digest == v.digest
    with pytest.raises(ValueError):
        reg.register("p", "t", "m1", "o", "o", classification_floor="secret-ish")
