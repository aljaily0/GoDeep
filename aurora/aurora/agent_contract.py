"""Unified, versioned Agent Execution Contract (AURORA Enterprise spec section 7).

Additive module: the legacy ``contracts.AgentResult`` / ``agent.AgentContext`` are untouched.
Models here are the platform-level contract; ``AgentResult`` in this module is the
*contract* result (use ``aurora.agent_contract.AgentResult`` explicitly).
"""
from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contracts import utc_now
from .principals import is_agent_principal

CONTRACT_VERSION = "aurora.agent-contract/v1"
SchemaVersion = Literal["aurora.agent-contract/v1"]
_Id = Field(min_length=1, max_length=200)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AutonomyLevel(StrEnum):
    L0 = "L0"  # analysis only
    L1 = "L1"  # sandbox
    L2 = "L2"  # branch / PR
    L3 = "L3"  # merge after verification + approval
    L4 = "L4"  # controlled deploy

    @property
    def rank(self) -> int:
        return int(self.value[1:])


DEFAULT_MAX_AUTONOMY = AutonomyLevel.L2


class AgentState(StrEnum):
    REGISTERED = "REGISTERED"
    VALIDATED = "VALIDATED"
    APPROVED = "APPROVED"
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    DEPRECATED = "DEPRECATED"


LEGAL_TRANSITIONS: dict[AgentState, frozenset[AgentState]] = {
    AgentState.REGISTERED: frozenset({AgentState.VALIDATED, AgentState.DEPRECATED}),
    AgentState.VALIDATED: frozenset({AgentState.APPROVED, AgentState.DEPRECATED}),
    AgentState.APPROVED: frozenset({AgentState.ACTIVE, AgentState.DEPRECATED}),
    AgentState.ACTIVE: frozenset({AgentState.SUSPENDED, AgentState.DEPRECATED}),
    AgentState.SUSPENDED: frozenset({AgentState.ACTIVE, AgentState.DEPRECATED}),
    AgentState.DEPRECATED: frozenset(),
}


class IllegalTransitionError(ValueError):
    def __init__(self, current: AgentState, target: AgentState) -> None:
        super().__init__(f"illegal lifecycle transition: {current.value} -> {target.value}")
        self.current, self.target = current, target


def check_transition(current: AgentState, target: AgentState) -> AgentState:
    if target not in LEGAL_TRANSITIONS[current]:
        raise IllegalTransitionError(current, target)
    return target


class ExecutionLimits(_Model):
    max_depth: int = Field(default=3, ge=0, le=32)
    max_steps: int = Field(default=50, ge=1, le=10_000)
    timeout_seconds: float = Field(default=300.0, gt=0, le=86_400, allow_inf_nan=False)
    cost_budget: float = Field(default=1.0, ge=0, allow_inf_nan=False)


class AgentCapability(_Model):
    name: str = Field(min_length=1, max_length=100)
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=dict)
    output_schema: dict[str, Any] = Field(default_factory=dict)


class SecurityPolicy(_Model):
    network_access: bool = False
    secret_access: bool = False
    data_classification: Literal["public", "internal", "confidential", "restricted"] = "internal"
    policy_version: str = "policy/v1"


class ModelRequirements(_Model):
    model_family: str | None = None
    min_context_tokens: int = Field(default=0, ge=0)
    required_features: list[str] = Field(default_factory=list)


class ExecutionEnvironment(_Model):
    runtime: str = "python"
    isolation: Literal["none", "process", "container"] = "container"


class EvaluationCriteria(_Model):
    metrics: list[str] = Field(default_factory=list)
    min_pass_rate: float = Field(default=0.0, ge=0, le=1)


class VersionHistoryEntry(_Model):
    version: str = Field(min_length=1)
    changed_at: datetime = Field(default_factory=utc_now)
    changed_by: str = "unknown"
    summary: str = ""


class AgentManifest(_Model):
    schema_version: SchemaVersion = CONTRACT_VERSION
    id: str = Field(min_length=1, max_length=100, pattern=r"^[a-z][a-z0-9_\-]*$")
    name: str = Field(min_length=1, max_length=160)
    version: str = Field(pattern=r"^\d+\.\d+\.\d+$")
    description: str = ""
    domain: str = Field(min_length=1, max_length=100)  # domain / center
    capabilities: list[AgentCapability] = Field(default_factory=list)
    input_schema: dict[str, Any] = Field(default_factory=dict)
    output_schema: dict[str, Any] = Field(default_factory=dict)
    tool_permissions: list[str] = Field(default_factory=list)
    execution_environment: ExecutionEnvironment = Field(default_factory=ExecutionEnvironment)
    resource_limits: ExecutionLimits = Field(default_factory=ExecutionLimits)
    timeout_seconds: float = Field(default=300.0, gt=0, allow_inf_nan=False)
    autonomy_level: AutonomyLevel = AutonomyLevel.L0
    max_autonomy_level: AutonomyLevel = DEFAULT_MAX_AUTONOMY
    security_policy: SecurityPolicy = Field(default_factory=SecurityPolicy)
    model_requirements: ModelRequirements = Field(default_factory=ModelRequirements)
    evaluation_criteria: EvaluationCriteria = Field(default_factory=EvaluationCriteria)
    version_history: list[VersionHistoryEntry] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> "AgentManifest":
        if len(set(self.tool_permissions)) != len(self.tool_permissions):
            raise ValueError("tool_permissions contains duplicates")
        if self.resource_limits.timeout_seconds < self.timeout_seconds:
            # manifest timeout may not exceed its own resource limit
            raise ValueError("timeout_seconds exceeds resource_limits.timeout_seconds")
        return self


class AgentExecutionContext(_Model):
    schema_version: SchemaVersion = CONTRACT_VERSION
    tenant_id: str = _Id
    project_id: str = _Id
    task_id: str = _Id
    trace_id: str = _Id
    sandbox_id: str = _Id
    policy_version: str = _Id
    agent_version: str = _Id
    model_version: str = _Id
    allowed_tools: list[str] = Field(default_factory=list)
    limits: ExecutionLimits = Field(default_factory=ExecutionLimits)
    depth: int = Field(default=0, ge=0)
    parent_task_id: str | None = None


class AgentRequest(_Model):
    schema_version: SchemaVersion = CONTRACT_VERSION
    request_id: str = Field(default_factory=lambda: str(uuid4()))
    agent_id: str = _Id
    requested_by: str = _Id  # principal making the request
    input: dict[str, Any] = Field(default_factory=dict)
    context: AgentExecutionContext


class EvidenceReference(_Model):
    uri: str = Field(min_length=1)
    kind: str = "artifact"
    digest: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")


class ProposedAction(_Model):
    action_type: str = Field(min_length=1)
    target: str = ""
    description: str = ""
    required_autonomy: AutonomyLevel = AutonomyLevel.L0
    requires_approval: bool = True
    payload: dict[str, Any] = Field(default_factory=dict)


class FailureCategory(StrEnum):
    """Top-level classes: the three MAST classes plus AURORA runtime/governance classes."""
    SPECIFICATION = "specification"            # MAST FC1: system design / specification issues
    MISALIGNMENT = "inter_agent_misalignment"  # MAST FC2
    VERIFICATION = "task_verification"         # MAST FC3
    GOVERNANCE = "governance"                  # AURORA: policy / guard / injection refusals
    RESOURCE = "resource"                      # AURORA: budgets, timeouts
    RUNTIME = "runtime"                        # AURORA: crashes, tool/infrastructure errors
    UNCLASSIFIED = "unclassified"


class FailureMode(StrEnum):
    """MAST-inspired failure taxonomy (Cemri et al. 2025, 14 modes in 3 classes), plus AURORA
    modes for failures MAST does not model (guard refusals, budgets, crashes). Labels for
    post-mortems and eval regression sets; the guard only sets the AURORA modes it can
    determine mechanically - MAST modes require a judge/human and are never auto-assigned."""
    # FC1 specification issues
    DISOBEY_TASK_SPEC = "fm_1_1_disobey_task_specification"
    DISOBEY_ROLE_SPEC = "fm_1_2_disobey_role_specification"
    STEP_REPETITION = "fm_1_3_step_repetition"
    CONTEXT_LOSS = "fm_1_4_loss_of_conversation_history"
    UNAWARE_TERMINATION = "fm_1_5_unaware_of_termination_conditions"
    # FC2 inter-agent misalignment
    CONVERSATION_RESET = "fm_2_1_conversation_reset"
    NO_CLARIFICATION = "fm_2_2_fail_to_ask_for_clarification"
    TASK_DERAILMENT = "fm_2_3_task_derailment"
    INFORMATION_WITHHOLDING = "fm_2_4_information_withholding"
    IGNORED_INPUT = "fm_2_5_ignored_other_agent_input"
    REASONING_ACTION_MISMATCH = "fm_2_6_reasoning_action_mismatch"
    # FC3 task verification
    PREMATURE_TERMINATION = "fm_3_1_premature_termination"
    INCOMPLETE_VERIFICATION = "fm_3_2_no_or_incomplete_verification"
    INCORRECT_VERIFICATION = "fm_3_3_incorrect_verification"
    # AURORA-specific
    POLICY_VIOLATION = "aur_policy_violation"
    INJECTION_BLOCKED = "aur_injection_blocked"
    RESOURCE_EXHAUSTED = "aur_resource_exhausted"
    RUNTIME_ERROR = "aur_runtime_error"
    UNCLASSIFIED = "aur_unclassified"

    @property
    def category(self) -> FailureCategory:
        return _FAILURE_CATEGORY[self]


_FAILURE_CATEGORY: dict[FailureMode, FailureCategory] = {
    **{m: FailureCategory.SPECIFICATION for m in (
        FailureMode.DISOBEY_TASK_SPEC, FailureMode.DISOBEY_ROLE_SPEC, FailureMode.STEP_REPETITION,
        FailureMode.CONTEXT_LOSS, FailureMode.UNAWARE_TERMINATION)},
    **{m: FailureCategory.MISALIGNMENT for m in (
        FailureMode.CONVERSATION_RESET, FailureMode.NO_CLARIFICATION, FailureMode.TASK_DERAILMENT,
        FailureMode.INFORMATION_WITHHOLDING, FailureMode.IGNORED_INPUT,
        FailureMode.REASONING_ACTION_MISMATCH)},
    **{m: FailureCategory.VERIFICATION for m in (
        FailureMode.PREMATURE_TERMINATION, FailureMode.INCOMPLETE_VERIFICATION,
        FailureMode.INCORRECT_VERIFICATION)},
    FailureMode.POLICY_VIOLATION: FailureCategory.GOVERNANCE,
    FailureMode.INJECTION_BLOCKED: FailureCategory.GOVERNANCE,
    FailureMode.RESOURCE_EXHAUSTED: FailureCategory.RESOURCE,
    FailureMode.RUNTIME_ERROR: FailureCategory.RUNTIME,
    FailureMode.UNCLASSIFIED: FailureCategory.UNCLASSIFIED,
}


class AgentError(_Model):
    code: str = Field(min_length=1)
    message: str = ""
    retryable: bool = False
    failure_mode: FailureMode | None = None   # additive (increment 3)


class ResultStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    REFUSED = "refused"


class ResultUsage(_Model):
    steps: int = 0
    cost: float = Field(default=0.0, allow_inf_nan=False)
    duration_seconds: float = 0.0


class AgentResult(_Model):
    schema_version: SchemaVersion = CONTRACT_VERSION
    request_id: str = _Id
    agent_id: str = _Id
    status: ResultStatus
    output: dict[str, Any] = Field(default_factory=dict)
    proposed_actions: list[ProposedAction] = Field(default_factory=list)
    evidence: list[EvidenceReference] = Field(default_factory=list)
    error: AgentError | None = None
    usage: ResultUsage = Field(default_factory=ResultUsage)
    approved_by: str | None = None

    @model_validator(mode="after")
    def _check(self) -> "AgentResult":
        if self.status != ResultStatus.SUCCEEDED and self.error is None:
            raise ValueError("non-succeeded result requires an error")
        if self.approved_by is not None and is_agent_principal(self.approved_by, [self.agent_id]):
            raise ValueError("an agent cannot approve agent output")
        return self


class EventType(StrEnum):
    STARTED = "execution.started"
    TOOL_ALLOWED = "tool.allowed"
    TOOL_DENIED = "tool.denied"
    STEP = "execution.step"
    BUDGET_EXCEEDED = "budget.exceeded"
    CHILD_SPAWNED = "execution.child"
    COMPLETED = "execution.completed"
    FAILED = "execution.failed"
    REFUSED = "execution.refused"
    TOOL_CALLED = "tool.called"
    TOOL_RESULT = "tool.result"
    TOOL_FAILED = "tool.failed"
    KILL_SWITCH = "killswitch.changed"
    INJECTION_BLOCKED = "injection.blocked"
    AUTONOMY_EXCEEDED = "autonomy.exceeded"
    AGENT_NOTE = "agent.note"   # the only type agent-held code may emit (GuardSession.emit)


class AgentExecutionEvent(_Model):
    schema_version: SchemaVersion = CONTRACT_VERSION
    event_id: str = Field(default_factory=lambda: str(uuid4()))
    type: EventType
    timestamp: datetime = Field(default_factory=utc_now)
    tenant_id: str = _Id
    project_id: str = _Id
    task_id: str = _Id
    trace_id: str = _Id
    agent_id: str = _Id
    detail: dict[str, Any] = Field(default_factory=dict)
    failure_mode: FailureMode | None = None   # additive (increment 3)


CONTRACT_MODELS: tuple[type[BaseModel], ...] = (
    AgentRequest, AgentExecutionContext, AgentManifest, AgentCapability, AgentResult,
    AgentExecutionEvent, AgentError, ProposedAction, EvidenceReference,
)
