"""Agent output validation + durable-output port in the Orchestrator (Phase 1)."""
import math

import pytest

from aurora.agent import Agent
from aurora.agent_contract import AgentManifest, EventType
from aurora.agent_output import (
    MAX_OUTPUT_BYTES, OutputInvalid, ValidatedOutput, canonical_json, validate_agent_output,
)
from aurora.contracts import AgentResult, TaskSpec, TaskStatus
from aurora.execution_guard import ExecutionGuard, ListEventSink
from aurora.orchestrator import GovernanceConfig, Orchestrator
from aurora.platform_registry import ManifestRegistry
from aurora.registry import AgentRegistry
from aurora.task_manager import InMemoryTaskManager


class Reporter(Agent):
    agent_id = "reporter"
    version = "1.0.0"
    result = None

    async def execute(self, task, context):
        return self.result or AgentResult(summary="done", metadata={"report": {"b": 1, "a": [1, 2]}})


class MemorySink:
    def __init__(self, fail=False, refs=None):
        self.calls, self.fail, self.refs = [], fail, refs

    def persist(self, spec, agent_id, version, trace_id, output):
        if self.fail:
            raise RuntimeError("db down: password=hunter2hunter2")
        self.calls.append((agent_id, version, trace_id, output))
        return ["artifact:abc"] if self.refs is None else self.refs


def build(sink=None, result=None, governed=True):
    agent = Reporter()
    agent.result = result
    if governed:
        m = AgentManifest(id="reporter", name="R", version="1.0.0", domain="engineering", tool_permissions=[])
        mr = ManifestRegistry()
        mr.register(m, "user:alice"); mr.validate(m.id, m.version, "user:v")
        mr.approve(m.id, m.version, "user:bob"); mr.activate(m.id, m.version, "user:bob")
        reg = AgentRegistry(manifests=mr)
        reg.register(agent)
        events = ListEventSink()
        return Orchestrator(reg, InMemoryTaskManager(), GovernanceConfig(ExecutionGuard(mr, events), "t1", "p1"),
                            output_sink=sink), events
    reg = AgentRegistry()
    reg.register(agent)
    return Orchestrator(reg, InMemoryTaskManager(), output_sink=sink), None


SPEC = lambda: TaskSpec(name="x", assigned_agent="reporter")


def test_validation_is_canonical_and_deterministic():
    a = validate_agent_output(AgentResult(summary="s", metadata={"report": {"b": 1, "a": 2}, "extra": [1]}))
    b = validate_agent_output(AgentResult(summary="s", metadata={"extra": [1], "report": {"a": 2, "b": 1}}))
    assert a.canonical == b.canonical and a.sha256 == b.sha256
    assert a.canonical == canonical_json({"summary": "s", "report": {"a": 2, "b": 1}, "metadata": {"extra": [1]}})
    assert a.size_bytes == len(a.canonical.encode())


@pytest.mark.parametrize("metadata", [
    {"report": [1, 2]}, {"report": "text"}, {"report": {"x": object()}}, {"report": {"x": math.nan}},
    {"report": {1: "non-string key"}}, {"report": {"x": {1, 2}}}])
def test_validation_rejects_non_json_or_non_object(metadata):
    with pytest.raises(OutputInvalid):
        validate_agent_output(AgentResult(metadata=metadata))


def test_validation_size_cap_and_depth():
    with pytest.raises(OutputInvalid):
        validate_agent_output(AgentResult(metadata={"report": {"x": "a" * (MAX_OUTPUT_BYTES + 1)}}))
    deep = cur = {}
    for _ in range(40):
        cur["n"] = {}; cur = cur["n"]
    with pytest.raises(OutputInvalid):
        validate_agent_output(AgentResult(metadata={"report": deep}))


async def test_success_persists_and_merges_refs():
    sink = MemorySink()
    orch, events = build(sink, AgentResult(summary="ok", output_refs=["artifact://own"],
                                           metadata={"report": {"k": "v"}}))
    rec = await orch.execute(SPEC())
    assert rec.status == TaskStatus.SUCCEEDED and rec.output_refs == ["artifact://own", "artifact:abc"]
    agent_id, version, trace, out = sink.calls[0]
    assert (agent_id, version) == ("reporter", "1.0.0") and trace and isinstance(out, ValidatedOutput)
    assert out.payload["report"] == {"k": "v"}
    assert events.events[-1].type == EventType.COMPLETED


async def test_invalid_output_fails_closed():
    sink = MemorySink()
    orch, events = build(sink, AgentResult(metadata={"report": ["not", "an", "object"]}))
    rec = await orch.execute(SPEC())
    assert rec.status == TaskStatus.FAILED and "OutputInvalid" in rec.error and not sink.calls
    assert events.events[-1].type == EventType.FAILED and events.events[-1].detail["code"] == "output_invalid"


async def test_sink_error_fails_closed_without_leaking_detail():
    orch, events = build(MemorySink(fail=True))
    rec = await orch.execute(SPEC())
    assert rec.status == TaskStatus.FAILED and "OutputPersistenceFailed" in rec.error
    assert "hunter2" not in rec.error and rec.output_refs == []
    assert events.events[-1].detail["code"] == "output_persistence_failed"


async def test_sink_returning_no_ref_fails_closed():
    orch, _ = build(MemorySink(refs=[]))
    rec = await orch.execute(SPEC())
    assert rec.status == TaskStatus.FAILED and "no reference" in rec.error


async def test_no_sink_behaviour_unchanged():
    orch, _ = build(None, AgentResult(output_refs=["artifact://own"], metadata={"report": [1]}))
    rec = await orch.execute(SPEC())
    assert rec.status == TaskStatus.SUCCEEDED and rec.output_refs == ["artifact://own"]


async def test_ungoverned_path_also_persists_and_fails_closed():
    sink = MemorySink()
    orch, _ = build(sink, governed=False)
    rec = await orch.execute(SPEC())
    assert rec.status == TaskStatus.SUCCEEDED and rec.output_refs == ["artifact:abc"]
    orch2, _ = build(MemorySink(fail=True), governed=False)
    assert (await orch2.execute(SPEC())).status == TaskStatus.FAILED
