"""Versioned prompt/model registry (Phase 5). In-memory; persistence is NOT implemented.

Versions are immutable and content-addressed (sha256 of text + model id). Promotion requires an
eval report sealed by the trusted ``EvalGate`` that passed, for this exact digest, against the
baseline that is currently promoted. The first version needs a passing report too (min score).
"""
from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass

from .contracts import utc_now
from .evals import EvalGate, EvalReport


class PromotionDenied(Exception):
    pass


@dataclass(frozen=True)
class PromptVersion:
    name: str
    version: int
    text: str
    model_id: str
    owner: str
    digest: str
    registered_by: str


class PromptRegistry:
    def __init__(self, gate: EvalGate) -> None:
        self._gate = gate
        self._versions: dict[str, list[PromptVersion]] = {}
        self._promoted: dict[str, int] = {}
        self.history: list[tuple[str, str, int, str]] = []   # (at, name, version, by)
        self._lock = threading.Lock()

    def register(self, name: str, text: str, model_id: str, owner: str,
                 registered_by: str) -> PromptVersion:
        if not all(isinstance(x, str) and x.strip() for x in (name, text, model_id, owner,
                                                               registered_by)):
            raise ValueError("name, text, model_id, owner, registered_by are required")
        digest = "sha256:" + hashlib.sha256(f"{model_id}\n{text}".encode()).hexdigest()
        with self._lock:
            vs = self._versions.setdefault(name, [])
            v = PromptVersion(name, len(vs) + 1, text, model_id, owner, digest, registered_by)
            vs.append(v)
            return v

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
