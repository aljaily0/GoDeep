"""Event contract registry + relayed envelope (Phase 6 increment 3). SQLite only; no network."""
import ast
import re
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.enterprise_core import enqueue_outbox_event, relay_outbox_events_once
from app.event_contracts import (CONTRACTS, EnvelopeRejected, EventContractError, TASK_OPERATIONS, parse_envelope,
                                 validate_event)
from app.models import Base, Company, OutboxEvent
from tests.event_helpers import FakeStreamRedis, make_event, task_payload

APP = Path(__file__).resolve().parents[1] / "app"


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, expire_on_commit=False)()
    s.add(Company(name="A"))
    s.commit()
    yield s
    s.close()
    engine.dispose()


def _calls(tree, name):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            if (isinstance(f, ast.Name) and f.id == name) or (isinstance(f, ast.Attribute) and f.attr == name):
                yield node


def _fstring_regex(node):
    parts = [re.escape(v.value) if isinstance(v, ast.Constant) else r"[a-z_]+" for v in node.values]
    return re.compile("^" + "".join(parts) + "$")


def test_every_producer_call_site_emits_a_registered_event_type():
    literals, patterns, sites = set(), [], 0
    for path in APP.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for call in _calls(tree, "enqueue_outbox_event"):
            if path.name == "enterprise_core.py" and isinstance(call.func, ast.Name) and len(call.args) < 3:
                continue
            arg = call.args[2] if len(call.args) > 2 else None
            if isinstance(arg, ast.Constant):
                literals.add(arg.value)
            elif isinstance(arg, ast.JoinedStr):
                patterns.append(_fstring_regex(arg))
            elif arg is not None:
                pytest.fail(f"{path.name}:{call.lineno}: event type must be a literal or f-string of literals")
            sites += 1
    assert sites >= 15 and literals
    assert not {t for t in literals if t not in CONTRACTS}, "unregistered producer event type"
    for pat in patterns:
        assert any(pat.match(t) for t in CONTRACTS), pat.pattern


def test_every_task_operation_literal_in_the_code_is_a_registered_task_event():
    """aurora.task.<operation>.v1 is built from the lifecycle `operation`: every literal operation must be registered."""
    ops = set()
    for path in APP.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "operation" and isinstance(node.value, ast.Constant) \
                    and isinstance(node.value.value, str):
                ops.add(node.value.value)
        for call in _calls(tree, "record_once"):
            if len(call.args) > 2 and isinstance(call.args[2], ast.Constant):
                ops.add(call.args[2].value)
    ops -= {"created"}                   # task.created has its own contract
    ops -= {o for o in ops if "." in o}  # approval operations ("engineering.plan.execute") are approval bindings, not task events
    assert len(ops) > 20
    assert not {o for o in ops if f"aurora.task.{o}.v1" not in CONTRACTS}
    assert set(TASK_OPERATIONS) >= ops


def test_registry_is_well_formed():
    for event_type, c in CONTRACTS.items():
        assert c.event_type == event_type and event_type.endswith(f".v{c.schema_version}") and c.required


def test_enqueue_refuses_unregistered_type_missing_key_wrong_aggregate_and_writes_nothing(db):
    org = db.query(Company).one().id
    with pytest.raises(EventContractError, match="not registered"):
        enqueue_outbox_event(db, org, "aurora.unknown.thing.v1", "task", 1, {"x": 1})
    with pytest.raises(EventContractError, match="missing required"):
        enqueue_outbox_event(db, org, "aurora.task.started.v1", "task", 1, {"task_id": 1})
    with pytest.raises(EventContractError, match="aggregate_type"):
        enqueue_outbox_event(db, org, "aurora.task.started.v1", "approval", 1, task_payload(org))
    with pytest.raises(EventContractError, match="JSON object"):
        enqueue_outbox_event(db, org, "aurora.task.started.v1", "task", 1, ["not", "an", "object"])
    with pytest.raises(ValueError):                                              # the older shape rule is unchanged
        enqueue_outbox_event(db, org, "task.started", "task", 1, task_payload(org))
    db.rollback()
    assert db.query(OutboxEvent).count() == 0
    row = make_event(db, org)                                                    # a valid one still passes
    assert row.event_type == "aurora.task.started.v1" and db.query(OutboxEvent).count() == 1


def test_validate_event_accepts_every_registered_type_with_exactly_its_required_keys():
    for event_type, c in CONTRACTS.items():
        validate_event(event_type, c.aggregates[0], {k: 1 for k in c.required})
        with pytest.raises(EventContractError):
            validate_event(event_type, c.aggregates[0], {k: 1 for k in c.required[:-1]})


def test_relayed_envelope_adds_version_time_and_producer_keeps_old_fields_and_bounds_the_stream(db):
    org = db.query(Company).one().id
    row = make_event(db, org)
    r = FakeStreamRedis()
    assert relay_outbox_events_once(db, r) == 1
    (_, fields), = r.entries("aurora:events")
    for old in ("event_id", "event_type", "organization_id", "aggregate_type", "aggregate_id", "correlation_id", "payload"):
        assert old in fields
    assert fields["event_id"] == row.id and fields["organization_id"] == str(org)
    assert fields["schema_version"] == "1" and fields["producer"] == "aurora-backend" and fields["aggregate_seq"] == "1"
    assert fields["occurred_at"].startswith(str(row.created_at.year)) and "T" in fields["occurred_at"]
    assert r.xadd_kwargs == [{"maxlen": 1_000_000, "approximate": True}]
    assert parse_envelope(fields).organization_id == org


@pytest.mark.parametrize("value,ok", [(999, False), (1000, True), (1_000_000, True), (100_000_000, True), (100_000_001, False)])
def test_stream_maxlen_setting_is_validated(value, ok):
    if ok:
        assert Settings(outbox_stream_maxlen=value).outbox_stream_maxlen == value
    else:
        with pytest.raises(ValidationError):
            Settings(outbox_stream_maxlen=value)


def _fields(db, **over):
    org = db.query(Company).one().id
    row = make_event(db, org)
    f = {"event_id": row.id, "event_type": row.event_type, "organization_id": str(org), "aggregate_type": "task",
         "aggregate_id": "1", "correlation_id": "", "payload": row.payload, "schema_version": "1",
         "occurred_at": "2026-01-01T00:00:00+00:00", "producer": "aurora-backend", "aggregate_seq": str(row.aggregate_seq)}
    f.update(over)
    return f


@pytest.mark.parametrize("over,reason", [
    ({"event_id": "not-a-uuid"}, "event_id_not_uuid"), ({"event_id": ""}, "event_id_not_uuid"),
    ({"organization_id": ""}, "organization_id_invalid"), ({"organization_id": "-3"}, "organization_id_invalid"),
    ({"organization_id": "0"}, "organization_id_invalid"), ({"organization_id": "1 or 1=1"}, "organization_id_invalid"),
    ({"event_type": "aurora.nope.v1"}, "event_type_unregistered"), ({"schema_version": "2"}, "schema_version_unsupported"),
    ({"aggregate_seq": ""}, "aggregate_seq_invalid"), ({"aggregate_seq": "0"}, "aggregate_seq_invalid"),
    ({"aggregate_seq": "-1"}, "aggregate_seq_invalid"), ({"payload": "{not json"}, "payload_not_json"), ({"payload": "[1]"}, "payload_not_object"),
    ({"payload": '{"task_id": 1}'}, "payload_missing_required_key"), ({"aggregate_type": "approval"}, "aggregate_invalid"),
])
def test_parse_envelope_rejects_malformed_envelopes(db, over, reason):
    with pytest.raises(EnvelopeRejected) as ei:
        parse_envelope(_fields(db, **over))
    assert ei.value.reason == reason


def test_parse_envelope_rejects_a_payload_that_names_another_tenant(db):
    f = _fields(db, organization_id="2")
    with pytest.raises(EnvelopeRejected) as ei:
        parse_envelope(f)                                    # the payload still says organization 1
    assert ei.value.reason == "organization_mismatch"


def test_aggregate_seq_is_per_aggregate_gapless_and_unique(db):
    from sqlalchemy.exc import IntegrityError
    org = db.query(Company).one().id
    other = Company(name="B")
    db.add(other)
    db.commit()
    a1 = [make_event(db, org, aggregate_id=1, op=op).aggregate_seq for op in ("started", "completed", "approved")]
    b1 = make_event(db, org, aggregate_id=2).aggregate_seq                      # another aggregate starts at 1
    c1 = make_event(db, other.id, aggregate_id=1).aggregate_seq                 # same aggregate id, another tenant: independent
    assert a1 == [1, 2, 3] and b1 == 1 and c1 == 1
    # several events of one aggregate inside ONE transaction are versioned consecutively
    x = [make_event(db, org, aggregate_id=3, op=op, commit=False).aggregate_seq for op in ("started", "completed")]
    db.commit()
    assert x == [1, 2]
    # the backstop: a duplicate version (lock bypassed) fails instead of reordering
    dup = OutboxEvent(id="11111111-1111-4111-8111-111111111111", organization_id=org, event_type="aurora.task.started.v1",
                      aggregate_type="task", aggregate_id="1", payload="{}", aggregate_seq=2)
    db.add(dup)
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()
