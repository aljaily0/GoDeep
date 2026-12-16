"""Intelligence port, fake model, golden-set eval gate (Phase 5). No network, no real model.

The gate runs a golden set against a candidate prompt version (and the currently promoted
baseline), and issues a sealed ``EvalReport``. ``PromptRegistry.promote`` accepts only a report
sealed by the gate it trusts, bound to the candidate digest and to the baseline that is
promoted *now* (stale or forged reports are refused). Fails closed.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from typing import Callable, Mapping, Protocol, Sequence, runtime_checkable


@runtime_checkable
class Intelligence(Protocol):
    """Model gateway port (Phase 2 item 5). Real adapters (LiteLLM etc.) are NOT implemented."""
    def complete(self, prompt: str, user_input: str) -> str: ...


class FakeModel:
    """Deterministic test model: ``rules`` maps a prompt substring to a function of the input."""

    def __init__(self, rules: Mapping[str, Callable[[str], str]], default: str = "") -> None:
        self._rules = dict(rules)
        self._default = default

    def complete(self, prompt: str, user_input: str) -> str:
        for marker, fn in self._rules.items():
            if marker in prompt:
                return fn(user_input)
        return self._default


@dataclass(frozen=True)
class GoldenCase:
    input: str
    expected: str


Scorer = Callable[[str, str], float]      # (output, expected) -> 0..1


def exact_match(output: str, expected: str) -> float:
    return 1.0 if output.strip() == expected.strip() else 0.0


def contains(output: str, expected: str) -> float:
    return 1.0 if expected.strip().casefold() in output.casefold() else 0.0


@dataclass(frozen=True)
class EvalReport:
    prompt_name: str
    candidate_digest: str
    candidate_score: float
    baseline_digest: str | None
    baseline_score: float | None
    passed: bool
    reason: str
    dataset_digest: str
    seal: str = ""


class EvalError(Exception):
    pass


class EvalGate:
    def __init__(self, cases: Sequence[GoldenCase], scorer: Scorer = exact_match, *,
                 min_score: float = 0.0, max_regression: float = 0.0,
                 models: Mapping[str, Intelligence], key: bytes | None = None) -> None:
        if not cases:
            raise EvalError("golden set is empty")       # no vacuous pass
        self._cases = tuple(cases)
        self._scorer = scorer
        self._min = min_score
        self._max_reg = max_regression
        self._models = dict(models)
        self._key = key or secrets.token_bytes(32)
        self._dataset = hashlib.sha256(
            repr([(c.input, c.expected) for c in self._cases]).encode()).hexdigest()

    def score(self, version) -> float:
        model = self._models.get(version.model_id)
        if model is None:
            raise EvalError(f"no model registered for {version.model_id!r}")
        total = 0.0
        for c in self._cases:
            s = float(self._scorer(model.complete(version.text, c.input), c.expected))
            total += min(1.0, max(0.0, s))
        return total / len(self._cases)

    def _seal(self, r: EvalReport) -> str:
        msg = "|".join(map(str, (r.prompt_name, r.candidate_digest, r.candidate_score,
                                 r.baseline_digest, r.baseline_score, r.passed,
                                 r.dataset_digest))).encode()
        return hmac.new(self._key, msg, hashlib.sha256).hexdigest()

    def evaluate(self, candidate, baseline=None) -> EvalReport:
        cs = self.score(candidate)
        bs = self.score(baseline) if baseline is not None else None
        passed, reason = True, "ok"
        if cs < self._min:
            passed, reason = False, f"score {cs:.3f} below minimum {self._min:.3f}"
        elif bs is not None and cs < bs - self._max_reg:
            passed, reason = False, (f"regression: {cs:.3f} < baseline {bs:.3f} "
                                     f"(allowed drop {self._max_reg:.3f})")
        r = EvalReport(candidate.name, candidate.digest, cs,
                       baseline.digest if baseline is not None else None, bs, passed, reason,
                       self._dataset)
        return EvalReport(**{**r.__dict__, "seal": self._seal(r)})

    def verify(self, r: EvalReport) -> bool:
        return isinstance(r, EvalReport) and hmac.compare_digest(r.seal, self._seal(r))
