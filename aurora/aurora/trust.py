"""Trust ports (ADR-0006): fail-closed verification gate with veto.

Pure Python (+ pydantic models). No I/O. Rules:
  * Verdict is ALLOW / DENY / INCONCLUSIVE; only unanimous ALLOW from every registered
    verifier AND presence of every required verifier yields an allow.
  * Missing required verifier, timeout, exception, INCONCLUSIVE, malformed result => DENY.
  * Any DENY is a veto; producer recommendations are carried for audit but never counted.
  * The producing principal(s) can never be the approver, and can never act as a verifier.
Increment 3 (LLM-as-judge / MAST findings):
  * Verifiers are DETERMINISTIC (tests, linters, policy, TVCP evidence) or ADVISORY (e.g. an
    LLM judge). Deterministic verifiers run first; advisory ones only run if every deterministic
    one allowed. Advisory verdicts can veto (DENY) but can never ALLOW alone: at least one
    deterministic verifier must ALLOW.
  * Independence: a verifier may declare a ``lineage`` (model family, principal). A verifier that
    shares the producer's model family or principal is refused. A verifier that requires
    independence (``requires_independence=True``, or any ADVISORY one when
    ``advisory_requires_independence``) is refused when its lineage, or the producer's
    ``producer_model_families``, is unknown (fail closed). Model families are compared
    case-insensitively (NFKC/casefold); this cannot detect a family that is mislabelled by
    whoever declares it - lineage declarations are trusted configuration.
Existing ``verification.DeploymentGate`` / ``tvcp.TVCPVerifier`` are reused via
``EvidenceVerifier`` rather than duplicated.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
import unicodedata
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Callable, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contracts import utc_now
from .ports import DecisionLedgerStore
from .principals import is_agent_principal, normalize_principal

from .verification import DeploymentGate, VerificationProvider


class ConsumeResult(StrEnum):
    CONSUMED = "consumed"
    REPLAYED = "replayed"          # already consumed (this or another process / before a restart)
    EXPIRED = "expired"            # past its validity window: never consumable
    INVALID = "invalid"            # not a verified, allowed decision of this gate
    STORE_ERROR = "store_error"    # the ledger failed: fail closed (not consumed)


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Verdict(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    INCONCLUSIVE = "inconclusive"


class VerificationRequest(_M):
    subject_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    subject_kind: str = Field(min_length=1)          # e.g. "artifact", "pull_request"
    tenant_id: str = Field(min_length=1)
    policy_version: str = Field(min_length=1)
    producer_principals: tuple[str, ...] = Field(min_length=1)  # who made the artifact
    approver: str | None = None                      # principal asking to approve, if any
    producer_recommendations: tuple[str, ...] = ()   # audit only; never influences the verdict
    producer_model_families: tuple[str, ...] = ()    # lineage of the producer (e.g. "claude")


class VerifierResult(_M):
    verifier_id: str = Field(min_length=1)
    verdict: Verdict
    reasons: tuple[str, ...] = ()


class GateDecision(_M):
    allowed: bool
    verdict: Verdict
    subject_digest: str
    policy_version: str
    reasons: tuple[str, ...] = ()
    results: tuple[VerifierResult, ...] = ()
    # Binding context, set by TrustGate and covered by the signature (I3A-3): a decision issued
    # for one tenant / subject kind / approver cannot be used for another.
    decision_id: str | None = None
    tenant_id: str | None = None
    subject_kind: str | None = None
    approver: str | None = None
    producer_principals: tuple[str, ...] = ()
    decided_at: datetime | None = None   # set by TrustGate; part of the signed payload
    signature: str | None = None         # HMAC issued by the TrustGate (see verify_decision)

    @model_validator(mode="after")
    def _consistent(self) -> "GateDecision":
        # An "allowed" decision must be internally coherent: no forging allowed=True with a
        # DENY verdict / veto results / reasons (I2A-7).
        if self.allowed and (self.verdict != Verdict.ALLOW or self.reasons
                             or any(r.verdict != Verdict.ALLOW for r in self.results)):
            raise ValueError("inconsistent GateDecision: allowed=True requires an unvetoed "
                             "ALLOW verdict with no reasons")
        return self

    def _signed_payload(self) -> bytes:
        return self.model_dump_json(exclude={"signature"}).encode()


class VerifierKind(StrEnum):
    DETERMINISTIC = "deterministic"   # tests, linters, policy engine, evidence checks
    ADVISORY = "advisory"             # e.g. LLM judge: may veto, never allow alone


class VerifierLineage(_M):
    """Declared provenance of a verifier, for independence checks."""
    model_family: str | None = None   # e.g. "gpt", "claude", "llama"; None = not a model / unknown
    principal: str | None = None      # the principal/org operating the verifier


def _norm(value: object) -> str:
    return unicodedata.normalize("NFKC", value).strip().casefold() if isinstance(value, str) else ""


@runtime_checkable
class Verifier(Protocol):
    """Required: ``verifier_id`` and ``verify``. Optional attributes (read with getattr, so
    existing verifiers keep working): ``kind`` (VerifierKind, default DETERMINISTIC),
    ``lineage`` (VerifierLineage), ``requires_independence`` (bool, default False)."""
    verifier_id: str

    async def verify(self, request: VerificationRequest) -> VerifierResult: ...


def _is_agent(principal: object) -> bool:
    return is_agent_principal(principal)     # shared normalising check (I2A-1)


class TrustGate:
    def __init__(self, verifiers: list[Verifier], required: frozenset[str] | set[str],
                 timeout_seconds: float = 30.0, *,
                 advisory_requires_independence: bool = True,
                 signing_key: bytes | None = None,
                 clock: Callable[[], datetime] = utc_now) -> None:
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) \
                or not (0 < timeout_seconds < float("inf")):
            raise ValueError("timeout_seconds must be a positive finite number")
        # Decisions are HMAC-signed with a per-gate secret (random unless ``signing_key`` is
        # given, e.g. a shared secret across processes). ReleaseController verifies them.
        if signing_key is not None and (not isinstance(signing_key, (bytes, bytearray))
                                        or len(signing_key) < 32):
            raise ValueError("signing_key must be at least 32 bytes")
        self._key = bytes(signing_key) if signing_key else secrets.token_bytes(32)
        self._clock = clock
        self.advisory_requires_independence = advisory_requires_independence
        self._verifiers = list(verifiers)
        self.required = frozenset(required)
        self.timeout_seconds = timeout_seconds

    def _sign(self, d: GateDecision) -> GateDecision:
        stamped = d.model_copy(update={"decided_at": self._clock(), "signature": None,
                                       "decision_id": secrets.token_hex(16)})
        sig = hmac.new(self._key, stamped._signed_payload(), hashlib.sha256).hexdigest()
        return stamped.model_copy(update={"signature": sig})

    def verify_decision(self, decision: object, max_age_seconds: float | None = 300.0) -> bool:
        """True only for an unmodified decision issued by THIS gate (or one sharing its key),
        not older than ``max_age_seconds`` (None = no age limit). Forged, edited, unsigned,
        future-dated or stale decisions are rejected."""
        if not isinstance(decision, GateDecision) or not decision.signature \
                or decision.decided_at is None:
            return False
        try:
            good = hmac.new(self._key, decision._signed_payload(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(good, decision.signature):
                return False
            if not (decision.allowed is True or decision.allowed is False):
                return False
            age = (self._clock() - decision.decided_at).total_seconds()
        except Exception:
            return False
        if age < -5:                       # issued "in the future"
            return False
        return max_age_seconds is None or age <= max_age_seconds

    def decision_expires_at(self, decision: GateDecision,
                            max_age_seconds: float | None = 300.0) -> datetime | None:
        """End of the validity window: ``decided_at + max_age_seconds`` (None = no age limit)."""
        if max_age_seconds is None or decision.decided_at is None:
            return None
        return decision.decided_at + timedelta(seconds=max_age_seconds)

    def consume_decision(self, decision: object, ledger: DecisionLedgerStore,
                         max_age_seconds: float | None = 300.0) -> ConsumeResult:
        """Verify ``decision`` (signature, freshness) and consume it ONCE in ``ledger``.
        Fail closed: anything but a clean ``True`` from the ledger (False, non-bool, any
        exception) is not a consumption. A replay through another gate / ledger instance
        sharing the same store, or after a restart, is REPLAYED. An expired decision is EXPIRED
        and never reaches the store."""
        if not isinstance(decision, GateDecision) or decision.allowed is not True \
                or not decision.decision_id:
            return ConsumeResult.INVALID
        if not self.verify_decision(decision, max_age_seconds):
            try:
                if self.verify_decision(decision, None):
                    return ConsumeResult.EXPIRED
            except Exception:
                pass
            return ConsumeResult.INVALID
        expires_at = self.decision_expires_at(decision, max_age_seconds)
        try:
            ok = ledger.consume(decision.decision_id, expires_at)
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            return ConsumeResult.STORE_ERROR
        if ok is True:
            return ConsumeResult.CONSUMED
        # False (or a malformed non-bool answer, treated as False): replayed or expired in-store
        if expires_at is not None:
            try:
                if self._clock() >= expires_at:
                    return ConsumeResult.EXPIRED
            except TypeError:
                pass
        return ConsumeResult.REPLAYED

    @staticmethod
    def _kind(v: Verifier) -> VerifierKind:
        try:
            return VerifierKind(getattr(v, "kind", VerifierKind.DETERMINISTIC))
        except ValueError:
            return VerifierKind.ADVISORY      # unknown kind: least trusted

    def _independence_problem(self, v: Verifier, request: VerificationRequest) -> str | None:
        lineage = getattr(v, "lineage", None)
        if lineage is not None and not isinstance(lineage, VerifierLineage):
            lineage, bad_lineage = None, True
        else:
            bad_lineage = False
        needs = (getattr(v, "requires_independence", False) is True
                 or (self._kind(v) == VerifierKind.ADVISORY and self.advisory_requires_independence))
        producers = {normalize_principal(p) for p in request.producer_principals}
        if lineage is not None and lineage.principal \
                and normalize_principal(lineage.principal) in producers:
            return "verifier principal is the producer"
        families = {_norm(f) for f in request.producer_model_families} - {""}
        fam = _norm(lineage.model_family) if lineage is not None else ""
        if fam and fam in families:
            return f"verifier shares the producer's model family ({fam})"
        if needs:
            if bad_lineage or lineage is None or not (fam or _norm(lineage.principal)):
                return "verifier lineage unknown; independence cannot be established"
            if not families:
                return "producer model lineage unknown; independence cannot be established"
            if not fam:
                return "verifier model family unknown; independence cannot be established"
        return None

    async def _one(self, v: Verifier, request: VerificationRequest) -> VerifierResult:
        vid = getattr(v, "verifier_id", "") or "unknown"
        producers = {normalize_principal(p) for p in request.producer_principals}
        if normalize_principal(vid) in producers or normalize_principal(f"agent:{vid}") in producers:
            return VerifierResult(verifier_id=vid, verdict=Verdict.DENY,
                                  reasons=("verifier is not independent of the producer",))
        problem = self._independence_problem(v, request)
        if problem:
            return VerifierResult(verifier_id=vid, verdict=Verdict.DENY,
                                  reasons=(f"not independent: {problem}",))
        started = time.monotonic()
        try:
            async def _run():
                # catch inside the task: SystemExit/GeneratorExit raised in a task would
                # otherwise escape into the event loop instead of becoming a decision
                try:
                    return await v.verify(request)
                except asyncio.CancelledError:
                    raise
                except BaseException as inner:
                    return inner
            res = await asyncio.wait_for(_run(), timeout=self.timeout_seconds)
            if isinstance(res, BaseException):
                raise res
            if time.monotonic() - started > self.timeout_seconds:
                # a synchronously blocking verifier cannot be pre-empted; its late answer is
                # discarded (I2A-8)
                return VerifierResult(verifier_id=vid, verdict=Verdict.DENY,
                                      reasons=("timeout (late result discarded)",))
            if not isinstance(res, VerifierResult):
                raise TypeError("verifier returned a malformed result")
            if res.verifier_id != vid:
                return VerifierResult(verifier_id=vid, verdict=Verdict.DENY,
                                      reasons=("verifier id mismatch in result",))
            return res
        except asyncio.TimeoutError:
            return VerifierResult(verifier_id=vid, verdict=Verdict.DENY, reasons=("timeout",))
        except BaseException as exc:  # fail closed on anything a verifier can raise
            if isinstance(exc, KeyboardInterrupt):
                raise
            if isinstance(exc, asyncio.CancelledError):
                task = asyncio.current_task()
                if task is not None and task.cancelling():   # the gate itself is being cancelled
                    raise
            return VerifierResult(verifier_id=vid, verdict=Verdict.DENY,
                                  reasons=(f"verifier error: {type(exc).__name__}",))

    async def evaluate(self, request: VerificationRequest) -> GateDecision:
        reasons: list[str] = []
        if request.approver is not None:
            if not request.approver or _is_agent(request.approver):
                reasons.append("approver must be a non-agent principal")
            if normalize_principal(request.approver) in {
                    normalize_principal(p) for p in request.producer_principals}:
                reasons.append("producer cannot approve its own artifact")
        present = {getattr(v, "verifier_id", "") for v in self._verifiers}
        for missing in sorted(self.required - present):
            reasons.append(f"required verifier missing: {missing}")
        if not self._verifiers:
            reasons.append("no verifiers configured")
        # deterministic first; advisory verifiers only run if every deterministic one allowed
        det = [v for v in self._verifiers if self._kind(v) == VerifierKind.DETERMINISTIC]
        adv = [v for v in self._verifiers if self._kind(v) != VerifierKind.DETERMINISTIC]
        det_results = tuple(await asyncio.gather(*(self._one(v, request) for v in det)))
        adv_results: tuple[VerifierResult, ...] = ()
        det_ok = bool(det_results) and all(r.verdict == Verdict.ALLOW for r in det_results)
        if self._verifiers and not det:
            reasons.append("advisory verdicts cannot allow alone: "
                           "no deterministic verifier configured")
        elif adv and det_ok:
            adv_results = tuple(await asyncio.gather(*(self._one(v, request) for v in adv)))
        elif adv:
            reasons.append("advisory verifiers not run: deterministic verification did not allow")
        results = det_results + adv_results
        for r in results:
            if r.verdict != Verdict.ALLOW:
                detail = f" ({'; '.join(r.reasons)})" if r.reasons else ""
                reasons.append(f"{r.verifier_id}: {r.verdict.value}{detail}")
        # a required verifier must have actually returned ALLOW
        allowed_ids = {r.verifier_id for r in results if r.verdict == Verdict.ALLOW}
        for missing in sorted(self.required - allowed_ids):
            if not any(missing in x for x in reasons):
                reasons.append(f"required verifier did not allow: {missing}")
        allowed = not reasons
        if allowed:
            verdict = Verdict.ALLOW
        elif any(r.verdict == Verdict.INCONCLUSIVE for r in results) and \
                not any(r.verdict == Verdict.DENY for r in results):
            verdict = Verdict.INCONCLUSIVE  # reported as such, but allowed is False (deny)
        else:
            verdict = Verdict.DENY
        return self._sign(GateDecision(
            allowed=allowed, verdict=verdict, subject_digest=request.subject_digest,
            policy_version=request.policy_version, reasons=tuple(reasons), results=results,
            tenant_id=request.tenant_id, subject_kind=request.subject_kind,
            approver=request.approver, producer_principals=request.producer_principals))

    def evaluate_sync(self, request: VerificationRequest) -> GateDecision:
        """For sync callers (e.g. ReleaseController). Not usable inside a running event loop."""
        return asyncio.run(self.evaluate(request))


class EvidenceVerifier:
    """Adapter: existing ``VerificationProvider`` (e.g. ``tvcp.TVCPVerifier``) + existing
    ``DeploymentGate`` rules => ``Verifier`` port. Reuses, does not reimplement, the checks."""

    def __init__(self, verifier_id: str, provider: VerificationProvider,
                 gate: DeploymentGate | None = None) -> None:
        self.verifier_id = verifier_id
        self._provider = provider
        self._gate = gate or DeploymentGate()

    async def verify(self, request: VerificationRequest) -> VerifierResult:
        evidence = await self._provider.verify(request.subject_digest)
        decision = self._gate.evaluate(request.subject_digest, evidence)
        return VerifierResult(verifier_id=self.verifier_id,
                              verdict=Verdict.ALLOW if decision.allowed else Verdict.DENY,
                              reasons=tuple(decision.reasons))


TRUST_MODELS: tuple[type[BaseModel], ...] = (VerificationRequest, VerifierResult, GateDecision)
