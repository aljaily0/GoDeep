from uuid import uuid4
import pytest
from aurora.agent import Agent, AgentContext
from aurora.contracts import AgentResult, TaskSpec, TaskStatus, VerificationEvidence, VerificationStatus
from aurora.orchestrator import Orchestrator
from aurora.registry import AgentRegistry
from aurora.task_manager import InMemoryTaskManager
from aurora.verification import DeploymentGate

class EchoAgent(Agent):
    agent_id = "echo"
    async def execute(self, task: TaskSpec, context: AgentContext) -> AgentResult:
        assert context.correlation_id
        return AgentResult(output_refs=["artifact://result"], summary="ok")

@pytest.mark.asyncio
async def test_orchestrator_executes_registered_agent():
    registry=AgentRegistry(); registry.register(EchoAgent())
    result=await Orchestrator(registry,InMemoryTaskManager()).execute(
        TaskSpec(name="demo",assigned_agent="echo"))
    assert result.status == TaskStatus.SUCCEEDED
    assert result.output_refs == ["artifact://result"]

@pytest.mark.asyncio
async def test_orchestrator_blocks_unsuccessful_dependency():
    registry=AgentRegistry(); registry.register(EchoAgent())
    tasks=InMemoryTaskManager()
    dep=TaskSpec(name="dependency",assigned_agent="echo")
    await tasks.create(dep)
    spec=TaskSpec(name="blocked",assigned_agent="echo",dependencies=[dep.task_id])
    result=await Orchestrator(registry,tasks).execute(spec)
    assert result.status == TaskStatus.BLOCKED

@pytest.mark.asyncio
async def test_task_idempotency_and_transition_rules():
    manager=InMemoryTaskManager()
    spec=TaskSpec(name="once",assigned_agent="echo",idempotency_key="same-request")
    first=await manager.create(spec)
    second=await manager.create(TaskSpec(name="ignored",assigned_agent="echo",
                                         idempotency_key="same-request"))
    assert first.spec.task_id == second.spec.task_id
    await manager.transition(first.spec.task_id,TaskStatus.RUNNING)
    with pytest.raises(ValueError):
        await manager.transition(first.spec.task_id,TaskStatus.PENDING)

def test_gate_fails_closed_without_evidence():
    decision=DeploymentGate().evaluate("sha256:"+"a"*64,None)
    assert not decision.allowed and decision.reasons

def test_gate_rejects_digest_mismatch():
    digest="sha256:"+"a"*64
    evidence=VerificationEvidence(
        artifact_digest="sha256:"+"b"*64,status=VerificationStatus.PASSED,
        checks={k:True for k in DeploymentGate.REQUIRED_CHECKS},
        verifier_id="tvcp-test",signature_verified=True)
    assert not DeploymentGate().evaluate(digest,evidence).allowed

def test_gate_accepts_complete_matching_evidence():
    digest="sha256:"+"c"*64
    evidence=VerificationEvidence(
        artifact_digest=digest,status=VerificationStatus.PASSED,
        checks={k:True for k in DeploymentGate.REQUIRED_CHECKS},
        verifier_id="tvcp-test",signature_verified=True)
    assert DeploymentGate().evaluate(digest,evidence).allowed
