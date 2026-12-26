import asyncio
from dataclasses import dataclass
from uuid import uuid4
from .agent import AgentContext
from .agent_contract import (
    AgentExecutionContext, AgentRequest, EventType, ExecutionLimits, FailureMode,
)
from .agent_output import OutputPersistenceFailed, OutputSink, validate_agent_output
from .contracts import TaskSpec, TaskStatus
from .execution_guard import ExecutionGuard, GuardViolation, failure_mode_for_code
from .platform_registry import RegistryError
from .registry import AgentRegistry
from .task_manager import InMemoryTaskManager


@dataclass
class GovernanceConfig:
    """Enables enforcement in the Orchestrator. ``guard.registry`` must be the same
    ManifestRegistry attached to the AgentRegistry. Tenant/project come from the caller
    (the backend), never from the task spec."""
    guard: ExecutionGuard
    tenant_id: str
    project_id: str
    sandbox_id: str = "sandbox-0"
    policy_version: str = "policy/v1"
    model_version: str = "none"
    requested_by: str = "system:orchestrator"
    limits: ExecutionLimits | None = None  # default: the agent manifest's own limits


class Orchestrator:
    def __init__(self, registry: AgentRegistry, tasks: InMemoryTaskManager,
                 governance: GovernanceConfig | None = None, output_sink: OutputSink | None = None) -> None:
        self.registry = registry
        self.tasks = tasks
        self.governance = governance
        self.output_sink = output_sink   # None = legacy behaviour (only the agent's own output_refs are kept)

    def _persist_output(self, spec: TaskSpec, agent, result, trace_id: str) -> list[str]:
        """Validate + durably persist the agent output; returns output_refs (agent's own + persisted). Fails closed:
        raises OutputInvalid / OutputPersistenceFailed, so the task can never be SUCCEEDED with a lost output."""
        refs = list(result.output_refs)
        if self.output_sink is None:
            return refs
        output = validate_agent_output(result)          # OutputInvalid
        try:
            persisted = self.output_sink.persist(spec, agent.agent_id, agent.version, trace_id, output)
        except Exception as exc:
            raise OutputPersistenceFailed(f"output sink failed: {type(exc).__name__}") from exc
        if not persisted or not all(isinstance(r, str) and r for r in persisted):
            raise OutputPersistenceFailed("output sink returned no reference")
        return refs + [r for r in persisted if r not in refs]

    async def _execute_governed(self, spec: TaskSpec):
        """Authorize through ExecutionGuard; enforce ACTIVE-only, allowed tools, budgets,
        timeout (pre-emptive via asyncio), autonomy cap. Never marks output approved."""
        g = self.governance
        try:
            agent, manifest = self.registry.get_executable(spec.assigned_agent)
            outside = set(spec.permissions) - set(manifest.tool_permissions)
            if outside:
                raise GuardViolation(f"task requests permissions outside manifest: {sorted(outside)}")
            ctx = AgentExecutionContext(
                tenant_id=g.tenant_id, project_id=g.project_id, task_id=str(spec.task_id),
                trace_id=str(uuid4()), sandbox_id=g.sandbox_id, policy_version=g.policy_version,
                agent_version=manifest.version, model_version=g.model_version,
                allowed_tools=sorted(spec.permissions),
                limits=g.limits or manifest.resource_limits)
            request = AgentRequest(agent_id=agent.agent_id, requested_by=g.requested_by,
                                   context=ctx)
            session = g.guard.authorize(request)
        except (RegistryError, LookupError, GuardViolation) as exc:
            return await self.tasks.transition(
                spec.task_id, TaskStatus.BLOCKED, error=f"refused: {type(exc).__name__}: {exc}")
        await self.tasks.transition(spec.task_id, TaskStatus.RUNNING)
        try:
            result = await asyncio.wait_for(
                agent.execute(spec, AgentContext(
                    correlation_id=ctx.trace_id, permitted_actions=frozenset(spec.permissions),
                    session=session)),
                timeout=session.limits.timeout_seconds)
            session.check_proposed_actions(result.metadata.get("proposed_actions", []))
            refs = self._persist_output(spec, agent, result, ctx.trace_id)
            session._emit(EventType.COMPLETED)
            return await self.tasks.transition(spec.task_id, TaskStatus.SUCCEEDED, output_refs=refs)
        except asyncio.TimeoutError:
            session._emit(EventType.BUDGET_EXCEEDED, budget="timeout",
                         limit=session.limits.timeout_seconds)
            session._emit(EventType.FAILED, code="budget_exceeded",
                          failure_mode=FailureMode.RESOURCE_EXHAUSTED)
            return await self.tasks.transition(spec.task_id, TaskStatus.FAILED,
                                               error="BudgetExceeded: timeout budget exceeded")
        except Exception as exc:
            code = getattr(exc, "code", type(exc).__name__)
            session._emit(EventType.FAILED, code=code, failure_mode=getattr(
                exc, "failure_mode", None) or failure_mode_for_code(code))
            return await self.tasks.transition(spec.task_id, TaskStatus.FAILED,
                                               error=f"{type(exc).__name__}: {exc}")

    async def execute(self, spec: TaskSpec):
        record = await self.tasks.create(spec)
        if record.status == TaskStatus.SUCCEEDED:
            return record
        for dependency_id in spec.dependencies:
            dependency = await self.tasks.get(dependency_id)
            if dependency.status != TaskStatus.SUCCEEDED:
                await self.tasks.transition(spec.task_id, TaskStatus.BLOCKED,
                                            error=f"dependency not successful: {dependency_id}")
                return await self.tasks.get(spec.task_id)
        if self.governance is not None:
            return await self._execute_governed(spec)
        if self.registry.manifests is not None:
            # A manifest registry is attached but no governance: running ungoverned would
            # ignore lifecycle (e.g. a SUSPENDED agent would run). Fail closed (I2A-5).
            return await self.tasks.transition(
                spec.task_id, TaskStatus.BLOCKED,
                error="refused: manifest registry attached but orchestrator has no governance")
        await self.tasks.transition(spec.task_id, TaskStatus.RUNNING)
        try:
            agent = self.registry.get(spec.assigned_agent)
            result = await agent.execute(
                spec, AgentContext(correlation_id=str(uuid4()),
                                   permitted_actions=frozenset(spec.permissions)))
            refs = self._persist_output(spec, agent, result, "")
            return await self.tasks.transition(spec.task_id, TaskStatus.SUCCEEDED, output_refs=refs)
        except Exception as exc:
            return await self.tasks.transition(spec.task_id, TaskStatus.FAILED,
                                               error=f"{type(exc).__name__}: {exc}")
