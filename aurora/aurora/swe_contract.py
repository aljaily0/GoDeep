"""Software Engineering Center contracts (ADR-0009): WorkOrder / PatchProposal / EvidenceBundle.

Versioned (``aurora.swe-contract/v1``), frozen, ``extra="forbid"``. Everything a coding worker
returns is UNTRUSTED data: a ``PatchProposal`` is a claim (diff + declared paths + base digest)
that the deterministic verifiers re-derive and check; nothing in it is believed.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .agent_contract import AutonomyLevel
from .contracts import utc_now
from .principals import is_agent_principal
from .trust import Verdict

SWE_CONTRACT_VERSION = "aurora.swe-contract/v1"
SweSchemaVersion = Literal["aurora.swe-contract/v1"]
DIGEST = r"^sha256:[a-f0-9]{64}$"
_Id = Field(min_length=1, max_length=200)
MAX_DIFF_CHARS = 1_000_000
MAX_FAILURE_OUTPUT_CHARS = 200_000


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def sha256_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_digest(obj: Any) -> str:
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
    return sha256_text(blob)


class WorkerIdentity(_M):
    """Who produced a proposal. ``model_family`` feeds verifier-independence checks (None =
    unknown, which makes independence unprovable for any verifier that needs it)."""
    worker_id: str = Field(pattern=r"^[a-z][a-z0-9_.\-]{0,99}$")
    version: str = Field(min_length=1, max_length=50, default="0")
    model_family: str | None = Field(default=None, max_length=100)

    @property
    def principal(self) -> str:
        return f"agent:{self.worker_id}"


class PatchScope(_M):
    """What a patch may touch. ``allowed_paths`` are fnmatch globs over posix-style relative
    paths (``*`` also matches ``/``). CI / secret / policy / VCS paths are never allowed,
    whatever the globs say."""
    allowed_paths: tuple[str, ...] = Field(default=("*",), min_length=1)
    allow_test_changes: bool = False
    allow_dependency_changes: bool = False
    max_files: int = Field(default=10, ge=1, le=200)
    max_changed_lines: int = Field(default=400, ge=1, le=20_000)
    max_diff_bytes: int = Field(default=200_000, ge=1, le=MAX_DIFF_CHARS)


class WorkOrder(_M):
    schema_version: SweSchemaVersion = SWE_CONTRACT_VERSION
    order_id: str = Field(default_factory=lambda: str(uuid4()), min_length=1, max_length=200)
    tenant_id: str = _Id
    project_id: str = _Id
    task_id: str = _Id
    trace_id: str = _Id
    requested_by: str = _Id                      # non-agent principal
    objective: str = Field(default="", max_length=4000)
    base_tree_digest: str = Field(pattern=DIGEST)
    test_command: tuple[str, ...] = Field(min_length=1)   # trusted, caller-supplied argv
    test_timeout_seconds: float = Field(default=120.0, gt=0, le=3600, allow_inf_nan=False)
    failure_output: str = Field(default="", max_length=MAX_FAILURE_OUTPUT_CHARS)  # UNTRUSTED
    scope: PatchScope = Field(default_factory=PatchScope)
    autonomy_level: AutonomyLevel = AutonomyLevel.L1

    @model_validator(mode="after")
    def _check(self) -> "WorkOrder":
        if self.autonomy_level not in (AutonomyLevel.L1, AutonomyLevel.L2):
            raise ValueError("software engineering orders are limited to autonomy L1 or L2")
        if is_agent_principal(self.requested_by):
            raise ValueError("requested_by must be a non-agent principal")
        if any((not isinstance(a, str)) or not a or "\x00" in a for a in self.test_command):
            raise ValueError("test_command must be a non-empty argv of non-empty strings")
        return self


class PatchProposal(_M):
    """Untrusted worker output. ``touched_paths`` is the worker's claim; verifiers recompute
    the real set from the diff and deny on mismatch."""
    schema_version: SweSchemaVersion = SWE_CONTRACT_VERSION
    proposal_id: str = Field(default_factory=lambda: str(uuid4()), min_length=1, max_length=200)
    order_id: str = _Id
    worker: WorkerIdentity
    base_tree_digest: str = Field(pattern=DIGEST)
    diff: str = Field(min_length=1, max_length=MAX_DIFF_CHARS)
    diff_sha256: str = Field(pattern=DIGEST)
    touched_paths: tuple[str, ...] = ()
    summary: str = Field(default="", max_length=2000)    # free text from the worker: data only
    provenance: Literal["external"] = "external"

    @model_validator(mode="after")
    def _check(self) -> "PatchProposal":
        if self.diff_sha256 != sha256_text(self.diff):
            raise ValueError("diff_sha256 does not match diff")
        return self

    @classmethod
    def build(cls, *, order_id: str, worker: WorkerIdentity, base_tree_digest: str, diff: str,
              touched_paths: tuple[str, ...] = (), summary: str = "") -> "PatchProposal":
        return cls(order_id=order_id, worker=worker, base_tree_digest=base_tree_digest,
                   diff=diff, diff_sha256=sha256_text(diff), touched_paths=touched_paths,
                   summary=summary)

    def digest(self) -> str:
        """Subject digest for the TrustGate: covers diff, base, worker identity, order."""
        return canonical_digest({
            "order_id": self.order_id, "base": self.base_tree_digest,
            "diff": self.diff_sha256, "worker": self.worker.model_dump(mode="json")})


class WorkerStatus(StrEnum):
    OK = "ok"
    NOT_CONFIGURED = "not_configured"   # no endpoint / credentials: nothing was attempted
    UNAVAILABLE = "unavailable"         # configured but cannot be reached / no transport
    FAILED = "failed"                   # ran but produced nothing usable


class WorkerOutcome(_M):
    status: WorkerStatus
    proposal: PatchProposal | None = None
    message: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _check(self) -> "WorkerOutcome":
        if (self.status == WorkerStatus.OK) != (self.proposal is not None):
            raise ValueError("a proposal is present if and only if status is ok")
        return self


class LocalizationResult(_M):
    method: Literal["deterministic_traceback"] = "deterministic_traceback"
    suspect_files: tuple[str, ...] = ()     # non-test source files referenced by the failure
    test_files: tuple[str, ...] = ()
    dropped_references: int = 0             # references rejected (outside repo, missing, ...)


class EvidenceItem(_M):
    verifier_id: str = _Id
    verdict: Verdict
    summary: str = Field(default="", max_length=1000)
    details: dict[str, Any] = Field(default_factory=dict)
    digest: str = Field(pattern=DIGEST)
    provenance: Literal["deterministic", "tool_output"] = "deterministic"

    @staticmethod
    def compute_digest(verifier_id: str, verdict: Verdict, summary: str,
                       details: dict[str, Any]) -> str:
        return canonical_digest({"v": verifier_id, "verdict": Verdict(verdict).value,
                                 "summary": summary, "details": details})

    @classmethod
    def build(cls, verifier_id: str, verdict: Verdict, summary: str,
              details: dict[str, Any] | None = None,
              provenance: Literal["deterministic", "tool_output"] = "deterministic"
              ) -> "EvidenceItem":
        d = dict(details or {})
        return cls(verifier_id=verifier_id, verdict=verdict, summary=summary[:1000], details=d,
                   digest=cls.compute_digest(verifier_id, verdict, summary[:1000], d),
                   provenance=provenance)

    @model_validator(mode="after")
    def _check(self) -> "EvidenceItem":
        if self.digest != self.compute_digest(self.verifier_id, self.verdict, self.summary,
                                              self.details):
            raise ValueError("evidence digest mismatch")
        return self


class EvidenceBundle(_M):
    schema_version: SweSchemaVersion = SWE_CONTRACT_VERSION
    bundle_id: str = Field(default_factory=lambda: str(uuid4()), min_length=1, max_length=200)
    order_id: str = _Id
    tenant_id: str = _Id
    base_tree_digest: str = Field(pattern=DIGEST)
    proposal_digest: str = Field(pattern=DIGEST)     # == GateDecision.subject_digest
    worker: WorkerIdentity
    localization: LocalizationResult
    items: tuple[EvidenceItem, ...] = ()
    created_at: datetime = Field(default_factory=utc_now)
    bundle_digest: str = Field(pattern=DIGEST)

    @staticmethod
    def compute_digest(**f: Any) -> str:
        return canonical_digest({
            "order_id": f["order_id"], "tenant_id": f["tenant_id"],
            "base": f["base_tree_digest"], "proposal": f["proposal_digest"],
            "worker": f["worker"].model_dump(mode="json"),
            "localization": f["localization"].model_dump(mode="json"),
            "items": [i.digest for i in f["items"]]})

    @classmethod
    def build(cls, *, order_id: str, tenant_id: str, base_tree_digest: str,
              proposal_digest: str, worker: WorkerIdentity, localization: LocalizationResult,
              items: tuple[EvidenceItem, ...]) -> "EvidenceBundle":
        d = cls.compute_digest(order_id=order_id, tenant_id=tenant_id,
                               base_tree_digest=base_tree_digest, proposal_digest=proposal_digest,
                               worker=worker, localization=localization, items=items)
        return cls(order_id=order_id, tenant_id=tenant_id, base_tree_digest=base_tree_digest,
                   proposal_digest=proposal_digest, worker=worker, localization=localization,
                   items=items, bundle_digest=d)

    @model_validator(mode="after")
    def _check(self) -> "EvidenceBundle":
        d = self.compute_digest(order_id=self.order_id, tenant_id=self.tenant_id,
                                base_tree_digest=self.base_tree_digest,
                                proposal_digest=self.proposal_digest, worker=self.worker,
                                localization=self.localization, items=self.items)
        if d != self.bundle_digest:
            raise ValueError("bundle_digest does not match content")
        return self


SWE_MODELS: tuple[type[BaseModel], ...] = (
    WorkOrder, PatchProposal, EvidenceBundle, EvidenceItem, WorkerIdentity, PatchScope,
    WorkerOutcome, LocalizationResult,
)
