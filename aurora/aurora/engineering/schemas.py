"""JSON schemas for the two model outputs. OpenAI strict-compatible: every object lists all properties in
``required`` and sets ``additionalProperties: false``; only type/properties/required/items/enum are used.
Bounds (counts, lengths, id formats) cannot be expressed in strict mode, so they are enforced in code by
``agent.check_interpretation_bounds`` and ``plan_validation.validate_plan``."""
from __future__ import annotations

ENGINEERING_PLAN_DOC_VERSION = "engineering-plan/1"
MAX_INSPECTION_REQUESTS = 15
MAX_STEPS = 30

_S = {"type": "string"}


def _o(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def _a(item: dict) -> dict:
    return {"type": "array", "items": item}


_SEV = {"type": "string", "enum": ["low", "medium", "high", "critical"]}

INTERPRETATION_SCHEMA: dict = _o({
    "intent": {"type": "string", "enum": ["feature", "bug_fix", "refactor", "investigation", "documentation",
                                          "test", "security", "performance", "other"]},
    "summary": _S,
    "requirements": _a(_o({"id": _S, "text": _S, "source": {"type": "string", "enum": ["user", "inferred"]}})),
    "ambiguities": _a(_S),
    "missing_information": _a(_S),
    "inspection_requests": _a(_o({"tool": _S, "args_json": _S, "reason": _S})),
})

PLAN_SCHEMA: dict = _o({
    "objective": _S,
    "findings": _a(_o({"statement": _S, "evidence_ids": _a(_S), "kind": {"type": "string", "enum": ["fact", "hypothesis"]}})),
    "assumptions": _a(_S),
    "recommendations": _a(_S),
    "affected_components": _a(_o({"name": _S, "paths": _a(_S), "evidence_ids": _a(_S)})),
    "proposed_changes": _a(_o({"description": _S, "paths": _a(_S),
                               "change_type": {"type": "string", "enum": ["add", "modify", "delete", "config", "docs", "test"]}})),
    "steps": _a(_o({"id": _S, "title": _S, "description": _S, "expected_result": _S,
                    "required_inputs": _a(_S), "required_permissions": _a(_S), "required_capabilities": _a(_S),
                    "depends_on": _a(_S), "risk_level": _SEV, "verification_criteria": _a(_S),
                    "requirement_ids": _a(_S)})),
    "risks": _a(_o({"description": _S, "severity": _SEV, "mitigation": _S})),
    "security_implications": _a(_S),
    "resource_estimate": _o({"complexity": {"type": "string", "enum": ["small", "medium", "large"]},
                             "estimated_files_changed": {"type": "integer"}}),
    "acceptance_criteria": _a(_o({"id": _S, "text": _S, "requirement_ids": _a(_S)})),
    "verification_strategy": _a(_S),
    "rollback_considerations": _a(_S),
})
