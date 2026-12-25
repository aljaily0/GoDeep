"""Event contract registry and wire envelope for the transactional outbox (docs/01-architecture/platform-architecture/EVENTING.md).

Every event type that a producer may enqueue is registered HERE with its payload schema version and the payload keys a consumer may
rely on. `enqueue_outbox_event` refuses (fail closed) any type that is not registered and any payload that lacks a required key,
so an undocumented event can never reach the stream. Adding a producer means adding its contract in the same change; a test
(`tests/test_event_contracts.py`) scans every producer call site and fails when one is missing.

Contract evolution: the `.vN` suffix of the type is the MAJOR version of the payload. Adding an optional key is compatible (same
type); removing/renaming/retyping a key needs a new type `...v2`, published next to v1 until every consumer has moved.

The relayed envelope is a flat string map (Redis stream fields). Fields that existed before this registry are unchanged:

    event_id, event_type, organization_id, aggregate_type, aggregate_id, correlation_id, payload (JSON text)

and four were added (backward compatible; old consumers ignore them): schema_version, occurred_at (outbox created_at, ISO 8601
UTC), producer (fixed "aurora-backend") and aggregate_seq (the per-aggregate version 1,2,3..., the consumer's version check).
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

PRODUCER = "aurora-backend"
EVENT_TYPE_RE = re.compile(r"^aurora\.[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+\.v([1-9][0-9]{0,2})$")
ENVELOPE_FIELDS = ("event_id", "event_type", "organization_id", "aggregate_type", "aggregate_id", "correlation_id",
                   "payload", "schema_version", "occurred_at", "producer", "aggregate_seq")


class EventContractError(ValueError):
    """The event is not registered, or its payload does not satisfy the registered contract (never published)."""


@dataclass(frozen=True)
class EventContract:
    event_type: str
    required: tuple[str, ...]
    schema_version: int = 1
    aggregates: tuple[str, ...] = ()
    description: str = ""


_EXECUTION_STARTED = ("execution_id", "organization_id", "task_id", "agent_id", "trace_id", "requested_by")

# Task journey operations that actually reach lifecycle.transition()/record_event()/reopen() today (every literal `operation=`
# argument and every engineering `record_once(..., "<op>")`). `created` is a separate contract below (different payload).
TASK_OPERATIONS = (
    "started", "completed", "approved", "rejected", "cancelled", "reopened", "content_changed", "completed_after_review",
    "analysis_started", "analysis_failed", "context_collected", "plan_proposed", "plan_validated", "plan_verified", "plan_ready",
    "plan_approved", "plan_changes_requested", "execution_requested", "execution_started", "workspace_prepared",
    "inference_recorded", "code_generated", "patch_validated", "build_completed", "tests_completed", "security_scanned",
    "verification_started", "verification_completed", "result_ready", "result_accepted", "result_rejected",
    "execution_failed", "execution_cancelled",
)
_TASK_KEYS = ("task_id", "organization_id", "operation", "seq", "from_state", "to_state")

# Software Product Manufacturing Center (migration 0052): every event also lands in the append-only factory_events timeline.
_FACTORY_KEYS = ("product_id", "organization_id", "trace_id", "actor_type", "result")
FACTORY_EVENTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("product_created", ("key", "family", "workflow_template")),
    ("product_status_changed", ("from_status", "to_status")),
    ("version_created", ("version_id", "version")),
    ("workflow_started", ("workflow_revision", "stations")),
    ("job_transitioned", ("job_id", "station_id", "from_status", "to_status", "attempt")),
    ("trace_linked", ("link_id", "from_type", "relation", "to_type")),
)

_CONTRACTS: tuple[EventContract, ...] = (
    EventContract("aurora.agent.execution.started.v1", _EXECUTION_STARTED, aggregates=("agent_execution",)),
    EventContract("aurora.agent.execution.completed.v1",
                  ("execution_id", "organization_id", "task_id", "agent_id", "status", "trace_id"),
                  aggregates=("agent_execution",)),
    EventContract("aurora.agent.execution.approved.v1", ("execution_id", "approval_id", "approved_by", "result_digest"),
                  aggregates=("agent_execution",)),
    EventContract("aurora.agent.kill_switch.changed.v1",
                  ("scope", "state", "previous", "changed", "organization_id", "changed_by"), aggregates=("kill_switch",)),
    EventContract("aurora.approval.requested.v1", ("id", "organization_id", "operation", "status"), aggregates=("approval",)),
    EventContract("aurora.approval.granted.v1", ("id", "operation", "status"), aggregates=("approval",)),
    EventContract("aurora.approval.rejected.v1", ("id", "organization_id", "operation", "status"), aggregates=("approval",)),
    EventContract("aurora.approval.consumed.v1",
                  ("id", "operation", "target_type", "target_id", "artifact_digest", "policy_version"),
                  aggregates=("approval",)),
    EventContract("aurora.engineering.execution_requested.v1",
                  ("task_id", "plan_version", "plan_digest", "artifact_id", "status"), aggregates=("task",)),
    EventContract("aurora.engineering.execution.started.v1", _EXECUTION_STARTED + ("plan_version", "plan_digest"),
                  aggregates=("agent_execution",)),
    EventContract("aurora.engineering.execution.completed.v1",
                  ("execution_id", "organization_id", "task_id", "agent_id", "status", "code", "trace_id"),
                  aggregates=("agent_execution",)),
    EventContract("aurora.engineering.result.reviewed.v1",
                  ("task_id", "execution_id", "organization_id", "decision", "diff_sha256", "reviewed_by"),
                  aggregates=("agent_execution",)),
    EventContract("aurora.task.created.v1", ("id", "organization_id"), aggregates=("task",)),
    *(EventContract(f"aurora.factory.{name}.v1", _FACTORY_KEYS + extra, aggregates=("factory_product",))
      for name, extra in FACTORY_EVENTS),
    *(EventContract(f"aurora.task.{op}.v1", _TASK_KEYS, aggregates=("task",)) for op in TASK_OPERATIONS),
)
CONTRACTS: Mapping[str, EventContract] = {c.event_type: c for c in _CONTRACTS}
assert len(CONTRACTS) == len(_CONTRACTS), "duplicate event contract"
assert all(EVENT_TYPE_RE.match(t) and int(EVENT_TYPE_RE.match(t).group(1)) == c.schema_version for t, c in CONTRACTS.items())


def contract_for(event_type: str) -> EventContract | None:
    return CONTRACTS.get(event_type)


def validate_event(event_type: str, aggregate_type: str, payload: Any) -> EventContract:
    """Fail closed: unregistered type, wrong aggregate type, non-object payload or a missing required key raises."""
    c = CONTRACTS.get(event_type)
    if c is None:
        raise EventContractError(f"event type {event_type!r} is not registered in app.event_contracts")
    if c.aggregates and aggregate_type not in c.aggregates:
        raise EventContractError(f"{event_type}: aggregate_type {aggregate_type!r} is not one of {c.aggregates}")
    if not isinstance(payload, dict):
        raise EventContractError(f"{event_type}: payload must be a JSON object")
    missing = [k for k in c.required if k not in payload]
    if missing:
        raise EventContractError(f"{event_type}: payload is missing required key(s) {missing}")
    return c


def _iso(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def build_envelope(row) -> dict[str, str]:
    """The relayed stream fields for an OutboxEvent row. All pre-existing fields keep their names and formats."""
    c = CONTRACTS.get(row.event_type)
    version = c.schema_version if c else _suffix_version(row.event_type)
    return {
        "event_id": row.id, "event_type": row.event_type, "organization_id": str(row.organization_id),
        "aggregate_type": row.aggregate_type, "aggregate_id": row.aggregate_id,
        "correlation_id": row.correlation_id, "payload": row.payload,
        "schema_version": str(version), "occurred_at": _iso(row.created_at), "producer": PRODUCER,
        "aggregate_seq": "" if row.aggregate_seq is None else str(row.aggregate_seq),
    }


def _suffix_version(event_type: str) -> int:
    m = EVENT_TYPE_RE.match(event_type or "")
    return int(m.group(1)) if m else 1


@dataclass(frozen=True)
class Envelope:
    """A parsed and validated stream message (consumer side)."""
    event_id: str
    event_type: str
    organization_id: int
    aggregate_type: str
    aggregate_id: str
    correlation_id: str
    schema_version: int
    occurred_at: str
    producer: str
    aggregate_seq: int = 0
    payload: dict = field(default_factory=dict)


class EnvelopeRejected(ValueError):
    """The message can never be processed (malformed, forged, unknown contract): ack-and-drop to the poison record."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def parse_envelope(fields: Mapping[Any, Any]) -> Envelope:
    """Validate a raw stream message. Raises EnvelopeRejected(reason) with a short machine reason (never the content)."""
    def get(name: str) -> str:
        v = fields.get(name)
        if v is None:
            v = fields.get(name.encode())
        if isinstance(v, bytes):
            try:
                v = v.decode("utf-8")
            except UnicodeDecodeError:
                raise EnvelopeRejected(f"{name}_not_utf8")
        return v if isinstance(v, str) else ""

    event_id = get("event_id")
    try:
        if str(uuid.UUID(event_id)) != event_id.lower() or len(event_id) != 36:
            raise ValueError
    except (ValueError, AttributeError):
        raise EnvelopeRejected("event_id_not_uuid")
    org_raw = get("organization_id")
    if not (org_raw.isascii() and org_raw.isdigit() and 0 < int(org_raw) < 2**31):
        raise EnvelopeRejected("organization_id_invalid")
    event_type = get("event_type")
    c = CONTRACTS.get(event_type)
    if c is None:
        raise EnvelopeRejected("event_type_unregistered")
    version_raw = get("schema_version") or str(c.schema_version)     # envelopes written before 0050 carry none: the type's own
    if not (version_raw.isascii() and version_raw.isdigit()) or int(version_raw) != c.schema_version:
        raise EnvelopeRejected("schema_version_unsupported")
    aggregate_type, aggregate_id = get("aggregate_type"), get("aggregate_id")
    if not aggregate_type or not aggregate_id or (c.aggregates and aggregate_type not in c.aggregates):
        raise EnvelopeRejected("aggregate_invalid")
    seq_raw = get("aggregate_seq")
    if not (seq_raw.isascii() and seq_raw.isdigit() and 0 < int(seq_raw) < 2**62):
        raise EnvelopeRejected("aggregate_seq_invalid")
    try:
        payload = json.loads(get("payload") or "null")
    except ValueError:
        raise EnvelopeRejected("payload_not_json")
    if not isinstance(payload, dict):
        raise EnvelopeRejected("payload_not_object")
    missing = [k for k in c.required if k not in payload]
    if missing:
        raise EnvelopeRejected("payload_missing_required_key")
    claimed = payload.get("organization_id")
    if claimed is not None and str(claimed) != str(int(org_raw)):
        raise EnvelopeRejected("organization_mismatch")          # the envelope tenant and the payload tenant disagree: forged
    return Envelope(event_id=event_id.lower(), event_type=event_type, organization_id=int(org_raw),
                    aggregate_type=aggregate_type, aggregate_id=aggregate_id, correlation_id=get("correlation_id"),
                    schema_version=c.schema_version, occurred_at=get("occurred_at"), producer=get("producer"),
                    aggregate_seq=int(seq_raw), payload=payload)
