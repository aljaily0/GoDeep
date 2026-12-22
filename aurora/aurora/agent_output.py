"""Agent output validation and the durable-output port (Phase 1: agent results must never be lost).

Flow: AgentResult -> ``validate_agent_output`` (JSON-only, size-capped, canonical) -> Orchestrator -> ``OutputSink.persist``
-> returned refs are merged into the task's ``output_refs``. The orchestrator fails the task (closed) when validation or
persistence fails; it never reports SUCCEEDED with a lost output. aurora defines only the port; the backend implements it.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from .contracts import AgentResult, TaskSpec

MAX_OUTPUT_BYTES = 256 * 1024
MAX_DEPTH = 32


class OutputInvalid(ValueError):
    code = "output_invalid"


class OutputPersistenceFailed(RuntimeError):
    code = "output_persistence_failed"


@dataclass(frozen=True)
class ValidatedOutput:
    payload: dict[str, Any]     # JSON-native copy: {"summary", "report"?, "metadata"?}
    canonical: str              # deterministic JSON (sorted keys, compact, UTF-8 safe)
    sha256: str                 # hex digest of canonical.encode("utf-8")
    size_bytes: int


@runtime_checkable
class OutputSink(Protocol):
    def persist(self, spec: TaskSpec, agent_id: str, version: str, trace_id: str,
                output: ValidatedOutput) -> list[str]:
        """Durably store the output (same transaction as the caller's own writes) and return its refs."""


def _check(value: Any, depth: int, path: str) -> Any:
    if depth > MAX_DEPTH:
        raise OutputInvalid(f"output nested deeper than {MAX_DEPTH} at {path}")
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise OutputInvalid(f"non-finite number at {path}")
        return value
    if isinstance(value, (list, tuple)):
        return [_check(v, depth + 1, f"{path}[{i}]") for i, v in enumerate(value)]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise OutputInvalid(f"non-string key at {path}")
            out[k] = _check(v, depth + 1, f"{path}.{k}")
        return out
    raise OutputInvalid(f"non-JSON value of type {type(value).__name__} at {path}")


def canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def seal_payload(payload: dict[str, Any]) -> ValidatedOutput:
    """Canonicalise + hash a payload (also used by the backend after redaction)."""
    canonical = canonical_json(payload)
    raw = canonical.encode("utf-8")
    if len(raw) > MAX_OUTPUT_BYTES:
        raise OutputInvalid(f"output is {len(raw)} bytes; the cap is {MAX_OUTPUT_BYTES}")
    return ValidatedOutput(payload=payload, canonical=canonical, sha256=hashlib.sha256(raw).hexdigest(),
                           size_bytes=len(raw))


def validate_agent_output(result: AgentResult) -> ValidatedOutput:
    """Canonical output of an agent run. ``metadata['report']`` must be an object when present; every other metadata key
    is kept under ``metadata`` so nothing an agent returned is dropped. Raises OutputInvalid (fail closed)."""
    metadata = dict(result.metadata or {})
    payload: dict[str, Any] = {"summary": _check(result.summary, 0, "summary")}
    if "report" in metadata:
        report = metadata.pop("report")
        if not isinstance(report, dict):
            raise OutputInvalid("agent report must be a JSON object")
        payload["report"] = _check(report, 0, "report")
    if metadata:
        payload["metadata"] = _check(metadata, 0, "metadata")
    try:
        return seal_payload(payload)
    except (TypeError, ValueError) as exc:
        if isinstance(exc, OutputInvalid):
            raise
        raise OutputInvalid(f"output is not serialisable: {type(exc).__name__}") from exc
