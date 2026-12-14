from datetime import datetime, timezone
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4
from pydantic import BaseModel, ConfigDict, Field

def utc_now() -> datetime:
    return datetime.now(timezone.utc)

class TaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    BLOCKED = "blocked"

class VerificationStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    MISSING = "missing"

class TaskSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: UUID = Field(default_factory=uuid4)
    name: str = Field(min_length=1, max_length=160)
    assigned_agent: str = Field(min_length=1, max_length=100)
    input_refs: list[str] = Field(default_factory=list)
    expected_outputs: list[str] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)
    permissions: list[str] = Field(default_factory=list)
    deadline: datetime | None = None
    dependencies: list[UUID] = Field(default_factory=list)
    idempotency_key: str | None = Field(default=None, max_length=200)

class TaskRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spec: TaskSpec
    status: TaskStatus = TaskStatus.PENDING
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    output_refs: list[str] = Field(default_factory=list)
    error: str | None = None

class AgentResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    output_refs: list[str] = Field(default_factory=list)
    summary: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)

class VerificationEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    artifact_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    status: VerificationStatus
    checks: dict[str, bool]
    verifier_id: str = Field(min_length=1)
    verified_at: datetime = Field(default_factory=utc_now)
    signature_verified: bool = False

class PromotionDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allowed: bool
    reasons: list[str] = Field(default_factory=list)
    artifact_digest: str
