"""Versioned prompt/model registry (Phase 5). In-memory; persistence is NOT implemented.

Versions are immutable and content-addressed (sha256 of text + model id). Promotion requires an
eval report sealed by the trusted ``EvalGate`` that passed, for this exact digest, against the
baseline that is currently promoted. The first version needs a passing report too (min score).
"""
from __future__ import annotations

import dataclasses
import hashlib
import threading
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from .contracts import utc_now
from .evals import EvalGate, EvalReport
from .principals import is_agent_principal, normalize_principal


class PromotionDenied(Exception):
    pass


class ApprovalDenied(Exception):
    """Prompt approval / amendment refused (governance). Fail closed."""


@dataclass(frozen=True)
class PromptVersion:
    name: str
    version: int
    text: str
    model_id: str
    owner: str
    digest: str
    registered_by: str
    # --- Phase 2 governance metadata (defaults keep the original 7-field construction valid) ---
    agent_id: str | None = None                       # bind the prompt to one agent ("id@version") or None
    model_requirements: tuple[str, ...] = ()          # required gateway capabilities
    input_schema: Mapping[str, Any] | None = None
    output_schema: Mapping[str, Any] | None = None
    classification_floor: str = "public"              # public|internal|confidential|restricted
    injection_notes: str = ""
    status: str = "draft"                             # draft | approved | retired
    approved_by: str | None = None
    approved_at: str | None = None
    eval_score: float | None = None
    eval_dataset_digest: str | None = None

    @property
    def prompt_id(self) -> str:
        return self.name


class PromptStore(Protocol):
    """Persistence port. The in-memory default is not durable; a DB-backed store implements the same shape."""
    def save(self, v: "PromptVersion") -> None: ...
    def load_all(self) -> list["PromptVersion"]: ...


class InMemoryPromptStore:
    def __init__(self) -> None:
        self._rows: dict[tuple[str, int], PromptVersion] = {}

    def save(self, v: PromptVersion) -> None:
        self._rows[(v.name, v.version)] = v

    def load_all(self) -> list[PromptVersion]:
        return sorted(self._rows.values(), key=lambda v: (v.name, v.version))


class PromptRegistry:
    def __init__(self, gate: EvalGate, store: PromptStore | None = None) -> None:
        self._gate = gate
        self._store = store
        self._versions: dict[str, list[PromptVersion]] = {}
        self._promoted: dict[str, int] = {}
        self.history: list[tuple[str, str, int, str]] = []   # (at, name, version, by)
        self._lock = threading.Lock()
        if store is not None:
            for v in store.load_all():
                self._versions.setdefault(v.name, []).append(v)

    def register(self, name: str, text: str, model_id: str, owner: str,
                 registered_by: str, *, agent_id: str | None = None,
                 model_requirements: tuple[str, ...] = (), input_schema: Mapping[str, Any] | None = None,
                 output_schema: Mapping[str, Any] | None = None, classification_floor: str = "public",
                 injection_notes: str = "") -> PromptVersion:
        if not all(isinstance(x, str) and x.strip() for x in (name, text, model_id, owner,
                                                               registered_by)):
            raise ValueError("name, text, model_id, owner, registered_by are required")
        digest = "sha256:" + hashlib.sha256(f"{model_id}\n{text}".encode()).hexdigest()
        with self._lock:
            vs = self._versions.setdefault(name, [])
            if str(classification_floor).lower() not in ("public", "internal", "confidential", "restricted"):
                raise ValueError("invalid classification_floor")
            v = PromptVersion(name, len(vs) + 1, text, model_id, owner, digest, registered_by,
                              agent_id=agent_id, model_requirements=tuple(model_requirements),
                              input_schema=input_schema, output_schema=output_schema,
                              classification_floor=str(classification_floor).lower(),
                              injection_notes=injection_notes)
            vs.append(v)
            if self._store is not None:
                self._store.save(v)
            return v

    # --- governed approval (Phase 2): only APPROVED versions are usable by the AI Gateway ---
    @staticmethod
    def _bare(principal: str) -> str:
        n = normalize_principal(principal)
        return n.split(":", 1)[1] if ":" in n else n

    def approve(self, name: str, version: int, approver: str,
                report: EvalReport | None = None) -> PromptVersion:
        """A human principal ("user:<id>") other than the owner and the registrant approves a draft whose
        eval report (sealed by the trusted gate, passing, for this exact digest) is supplied."""
        if not isinstance(approver, str) or not approver.strip():
            raise ApprovalDenied("approver required")
        norm = normalize_principal(approver)
        if not norm.startswith("user:") or is_agent_principal(approver):
            raise ApprovalDenied("only a human user principal can approve")
        with self._lock:
            cand = self.get(name, version)
            if cand is None:
                raise ApprovalDenied("unknown version")
            if cand.status != "draft":
                raise ApprovalDenied(f"version is {cand.status}; only drafts can be approved")
            who = self._bare(approver)
            if who in (self._bare(cand.owner), self._bare(cand.registered_by)):
                raise ApprovalDenied("owner/registrant cannot approve their own prompt")
            if report is None or not self._gate.verify(report) or report.prompt_name != name \
                    or report.candidate_digest != cand.digest or not report.passed:
                raise ApprovalDenied("a passing eval report sealed by the trusted gate is required")
            done = dataclasses.replace(cand, status="approved", approved_by=norm,
                                       approved_at=utc_now().isoformat(), eval_score=report.candidate_score,
                                       eval_dataset_digest=report.dataset_digest)
            self._versions[name][version - 1] = done
            self.history.append((done.approved_at, name, version, norm))
            if self._store is not None:
                self._store.save(done)
            return done

    def retire(self, name: str, version: int, by: str) -> PromptVersion:
        norm = normalize_principal(by) if isinstance(by, str) else ""
        if not norm.startswith("user:") or is_agent_principal(by):
            raise ApprovalDenied("only a human user principal can retire")
        with self._lock:
            cand = self.get(name, version)
            if cand is None:
                raise ApprovalDenied("unknown version")
            done = dataclasses.replace(cand, status="retired")
            self._versions[name][version - 1] = done
            if self._store is not None:
                self._store.save(done)
            return done

    def amend_draft(self, name: str, version: int, by: str, **changes: Any) -> PromptVersion:
        """Metadata changes on a DRAFT only. Approved/retired versions are immutable (register a new version);
        agents can never amend. Text/model changes are not possible: they change the digest => new version."""
        allowed = {"classification_floor", "injection_notes", "output_schema", "input_schema",
                   "model_requirements", "agent_id"}
        if is_agent_principal(by) or not isinstance(by, str) or not by.strip():
            raise ApprovalDenied("agents cannot modify prompts")
        if set(changes) - allowed:
            raise ApprovalDenied("field not amendable")
        with self._lock:
            cand = self.get(name, version)
            if cand is None:
                raise ApprovalDenied("unknown version")
            if cand.status != "draft":
                raise ApprovalDenied("approved versions are immutable; register a new version")
            done = dataclasses.replace(cand, **changes)
            self._versions[name][version - 1] = done
            if self._store is not None:
                self._store.save(done)
            return done

    def get_approved(self, name: str, version: int | None = None) -> PromptVersion | None:
        """The APPROVED version to use: the given one if approved, else the latest approved. Never a draft."""
        with self._lock:
            if version is not None:
                v = self.get(name, version)
                return v if v is not None and v.status == "approved" else None
            for v in reversed(self._versions.get(name, [])):
                if v.status == "approved":
                    return v
            return None

    def get(self, name: str, version: int) -> PromptVersion | None:
        vs = self._versions.get(name, [])
        return vs[version - 1] if 1 <= version <= len(vs) else None

    def versions(self, name: str) -> tuple[PromptVersion, ...]:
        return tuple(self._versions.get(name, ()))

    def promoted(self, name: str) -> PromptVersion | None:
        n = self._promoted.get(name)
        return self.get(name, n) if n else None

    def evaluate(self, name: str, version: int) -> EvalReport:
        cand = self.get(name, version)
        if cand is None:
            raise PromotionDenied("unknown version")
        return self._gate.evaluate(cand, self.promoted(name))

    def promote(self, name: str, version: int, report: EvalReport, promoted_by: str) -> PromptVersion:
        cand = self.get(name, version)
        if cand is None:
            raise PromotionDenied("unknown version")
        if not promoted_by or not promoted_by.strip():
            raise PromotionDenied("promoted_by required")
        with self._lock:
            if not self._gate.verify(report):
                raise PromotionDenied("eval report is not sealed by the trusted gate")
            if report.candidate_digest != cand.digest or report.prompt_name != name:
                raise PromotionDenied("eval report is for a different version")
            cur = self.promoted(name)
            if report.baseline_digest != (cur.digest if cur else None):
                raise PromotionDenied("eval report is stale (baseline changed)")
            if not report.passed:
                raise PromotionDenied(f"eval gate failed: {report.reason}")
            self._promoted[name] = version
            self.history.append((utc_now().isoformat(), name, version, promoted_by))
            return cand
