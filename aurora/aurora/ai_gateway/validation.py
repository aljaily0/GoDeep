"""Minimal JSON-Schema validator (strict subset) for structured output and tool arguments.

Supported keywords only; anything else is rejected at request time (``SchemaUnsupported``) so a schema can
never silently weaken validation. Error strings carry paths and keyword names, never the offending values.
"""
from __future__ import annotations

import math
from typing import Any, Mapping

_TYPES = {"string", "number", "integer", "boolean", "object", "array", "null"}
_ANNOTATIONS = {"description", "title"}
_KEYWORDS = _ANNOTATIONS | {"type", "properties", "required", "additionalProperties", "enum", "items",
                            "maxLength", "minLength", "minimum", "maximum", "minItems", "maxItems"}
MAX_DEPTH = 16


class SchemaUnsupported(ValueError):
    pass


def check_schema(schema: Any, *, _depth: int = 0, _path: str = "$") -> None:
    """Reject schemas using keywords outside the supported subset. Objects must set additionalProperties=false."""
    if _depth > MAX_DEPTH:
        raise SchemaUnsupported(f"{_path}: schema too deep")
    if not isinstance(schema, Mapping):
        raise SchemaUnsupported(f"{_path}: schema must be an object")
    for k in schema:
        if k not in _KEYWORDS:
            raise SchemaUnsupported(f"{_path}: unsupported keyword {str(k)[:40]!r}")
    t = schema.get("type")
    if t is not None and t not in _TYPES:
        raise SchemaUnsupported(f"{_path}: unsupported type")
    if t == "object" or "properties" in schema:
        if t != "object":
            raise SchemaUnsupported(f"{_path}: properties requires type object")
        if schema.get("additionalProperties") is not False:
            raise SchemaUnsupported(f"{_path}: objects must set additionalProperties=false")
        props = schema.get("properties", {})
        if not isinstance(props, Mapping):
            raise SchemaUnsupported(f"{_path}: properties must be an object")
        req = schema.get("required", [])
        if not isinstance(req, (list, tuple)) or any(r not in props for r in req):
            raise SchemaUnsupported(f"{_path}: required must list declared properties")
        for name, sub in props.items():
            check_schema(sub, _depth=_depth + 1, _path=f"{_path}.{name}")
    elif "required" in schema or "additionalProperties" in schema:
        raise SchemaUnsupported(f"{_path}: object keyword on non-object")
    if "items" in schema:
        if t != "array":
            raise SchemaUnsupported(f"{_path}: items requires type array")
        check_schema(schema["items"], _depth=_depth + 1, _path=f"{_path}[]")
    if "enum" in schema and (not isinstance(schema["enum"], (list, tuple)) or not schema["enum"]):
        raise SchemaUnsupported(f"{_path}: enum must be a non-empty list")
    for k in ("maxLength", "minLength", "minItems", "maxItems"):
        if k in schema and (not isinstance(schema[k], int) or isinstance(schema[k], bool) or schema[k] < 0):
            raise SchemaUnsupported(f"{_path}: {k} must be a non-negative integer")
    for k in ("minimum", "maximum"):
        if k in schema and (not isinstance(schema[k], (int, float)) or isinstance(schema[k], bool)):
            raise SchemaUnsupported(f"{_path}: {k} must be a number")


def _type_ok(t: str, v: Any) -> bool:
    if t == "string":
        return isinstance(v, str)
    if t == "boolean":
        return isinstance(v, bool)
    if t == "null":
        return v is None
    if t == "integer":
        return isinstance(v, int) and not isinstance(v, bool)
    if t == "number":
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    if t == "object":
        return isinstance(v, dict)
    if t == "array":
        return isinstance(v, list)
    return False


def validate(schema: Mapping[str, Any], value: Any, *, _path: str = "$", _depth: int = 0) -> list[str]:
    """Return a list of violations (empty = valid). Assumes ``check_schema`` already passed."""
    errs: list[str] = []
    if _depth > MAX_DEPTH:
        return [f"{_path}: too deep"]
    t = schema.get("type")
    if t is not None and not _type_ok(t, value):
        return [f"{_path}: expected {t}"]
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{_path}: not in enum")
    if isinstance(value, str):
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errs.append(f"{_path}: too long")
        if "minLength" in schema and len(value) < schema["minLength"]:
            errs.append(f"{_path}: too short")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errs.append(f"{_path}: below minimum")
        if "maximum" in schema and value > schema["maximum"]:
            errs.append(f"{_path}: above maximum")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for r in schema.get("required", ()):
            if r not in value:
                errs.append(f"{_path}.{r}: missing")
        for k, v in value.items():
            if k in props:
                errs.extend(validate(props[k], v, _path=f"{_path}.{k}", _depth=_depth + 1))
            elif schema.get("additionalProperties") is False:
                errs.append(f"{_path}: unexpected property")
    if isinstance(value, list):
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errs.append(f"{_path}: too many items")
        if "minItems" in schema and len(value) < schema["minItems"]:
            errs.append(f"{_path}: too few items")
        if "items" in schema:
            for i, v in enumerate(value):
                errs.extend(validate(schema["items"], v, _path=f"{_path}[{i}]", _depth=_depth + 1))
    return errs
