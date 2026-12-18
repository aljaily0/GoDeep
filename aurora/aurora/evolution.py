"""Phase 8 controlled evolution (kernel part): proposals for agent/prompt/workflow changes only,
shadow -> canary -> promote with rollback, human approval + TrustGate verdict bound to the exact
proposal digest, and a protected-path guard. In-process, port-based, fail-closed, no new
dependency.

WHAT IS REAL vs NOT DONE (see docs/EVOLUTION_PHASE8.md):
  * Real and tested: proposal validation (kind/target allow-list, protected-path guard with
    canonicalisation), no autonomy raise / no tool or permission widening, stage machine,
    separation of duties, digest-bound approval and verdict (single-use), audited transitions,
    rollback to the previous agent version, repo-layer path check, runtime-layer enforcement.
  * Contract + fake only: the DB layer (``ProtectedKeyStore`` / ``GuardedInMemoryStore``). The
    real database enforcement belongs in the backend and is NOT done here.
  * Not done: CI wiring of ``check_changeset_paths`` / ``main``, a real metrics source, real
    shadow/canary traffic routing, authenticated principals (the caller must supply them).
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
import unicodedata
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Iterable, Mapping, Protocol, runtime_checkable

from .agent_contract import AgentManifest, AgentState
from .platform_registry import ManifestRegistry, RegistryError
from .ports import DecisionLedgerStore, InMemoryDecisionLedger
from .principals import _CONFUSABLES, Principal, is_agent_principal, normalize_principal
from .trust import ConsumeResult, GateDecision, TrustGate, VerificationRequest, Verdict
from .trust_deploy import TrustEvidenceLog

ENGINE_PRINCIPAL = "system:evolution-engine"
SUBJECT_KIND = "evolution_proposal"
_ID = re.compile(r"[a-z0-9][a-z0-9_\-]{0,63}")
_MAX_TARGET = 512
_MAX_CONTENT = 256 * 1024
_ISOLATION_RANK = {"none": 0, "process": 1, "container": 2}
_CLASSIFICATION_RANK = {"public": 0, "internal": 1, "confidential": 2, "restricted": 3}
_INVISIBLE_EXTRA = frozenset("\u3164\uffa0\u115f\u1160\u2800\u17b4\u17b5\ufffc")


class EvolutionError(Exception):
    """Base class for evolution refusals."""


class ProtectedPathError(EvolutionError):
    """A write/proposal touched a protected (or malformed, hence untrusted) target."""


class EvolutionRefused(EvolutionError):
    def __init__(self, reasons: Iterable[str]) -> None:
        self.reasons = tuple(reasons)
        super().__init__("; ".join(self.reasons))


# --- canonicalisation + protected-path policy -----------------------------------------------
def canonical_target(raw: object) -> str:
    """Canonical form of a repo path / DB key used for ALL matching. Anything ambiguous is
    refused (ValueError) rather than "cleaned": traversal, absolute/drive paths, percent
    escapes, invisible/control characters, trailing dot/space segments, 8.3 short names,
    symlink-looking names and any non-ASCII text that survives NFKC + confusable folding."""
    if not isinstance(raw, str) or not raw:
        raise ValueError("target must be a non-empty string")
    if len(raw) > _MAX_TARGET:
        raise ValueError("target too long")
    for ch in raw:
        if unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") \
                or ch in _INVISIBLE_EXTRA:
            raise ValueError("target contains control or invisible characters")
    s = unicodedata.normalize("NFKC", raw).casefold().translate(_CONFUSABLES)
    s = unicodedata.normalize("NFKC", s).casefold()
    if not s.isascii():
        raise ValueError("target contains non-ASCII characters that cannot be folded")
    s = s.replace("\\", "/")
    if "%" in s or ":" in s or "->" in s:
        raise ValueError("target contains an escape, drive/stream marker or link notation")
    if s.startswith("/") or s.startswith("~"):
        raise ValueError("target must be relative")
    parts = s.split("/")
    for p in parts:
        if p in ("", ".", ".."):
            raise ValueError("target has empty, '.' or '..' segments")
        if p != p.strip() or p.endswith(".") or re.search(r"~\d", p):
            raise ValueError("target segment is not canonical")
    return "/".join(parts)


def _glob_to_re(pattern: str) -> re.Pattern[str]:
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


DEFAULT_PROTECTED_PATTERNS: tuple[str, ...] = (
    # trust roots / key material
    "**/trust*", "**/trust_roots/**", "**/*signing*", "**/*keyring*", "**/*.pem", "**/*.key",
    # approvals
    "**/approval*", "**/approvals/**",
    # security policy
    "**/policies/**", "**/security_policy/**", "**/security_policy*", "**/security-policy*",
    # verifier configuration
    "**/verifier*", "**/verifier_config/**", "**/verification*", "**/tvcp*",
    "**/execution_guard*", "**/tool_gateway*",
    # the evolution machinery and its policy
    "**/evolution*", "**/evolution_policy/**",
    # CI / repository control
    "**/.github/**", "**/.git/**", "**/.git*", "**/codeowners*", "**/ci/**",
)
DEFAULT_PROTECTED_AGENT_PATTERNS: tuple[str, ...] = (
    "evolution*", "*verifier*", "trust*", "*approval*", "security*", "*guard*")
DEFAULT_ALLOWED_ROOTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("prompt", ("prompts/",)), ("workflow", ("workflows/",)))


@dataclass(frozen=True)
class EvolutionPolicy:
    """The single source of truth for what evolution may never touch. Immutable; the engine
    pins its digest at construction and re-checks it on every operation. The policy file/key
    is itself covered by the protected patterns (``**/evolution*``, ``evolution_policy/**``)."""
    protected_patterns: tuple[str, ...] = DEFAULT_PROTECTED_PATTERNS
    protected_agent_patterns: tuple[str, ...] = DEFAULT_PROTECTED_AGENT_PATTERNS
    allowed_roots: tuple[tuple[str, tuple[str, ...]], ...] = DEFAULT_ALLOWED_ROOTS
    shadow_min_samples: int = 20
    canary_min_samples: int = 20
    max_error_rate: float = 0.01
    max_content_bytes: int = _MAX_CONTENT

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            [self.protected_patterns, self.protected_agent_patterns, self.allowed_roots,
             self.shadow_min_samples, self.canary_min_samples, self.max_error_rate,
             self.max_content_bytes], sort_keys=True, default=str).encode()).hexdigest()

    def is_protected(self, target: object) -> bool:
        """True if protected OR not canonicalisable (untrusted input is treated as protected)."""
        try:
            self.check_target(target)
        except ProtectedPathError:
            return True
        return False

    def check_target(self, target: object) -> str:
        """Return the canonical target or raise ProtectedPathError."""
        try:
            c = canonical_target(target)
        except ValueError as e:
            raise ProtectedPathError(f"refused untrusted target {target!r}: {e}") from None
        if any(_glob_to_re(p).fullmatch(c) for p in self.protected_patterns):
            raise ProtectedPathError(f"protected target: {c}")
        return c

    def is_protected_agent(self, agent_id: object) -> bool:
        if not isinstance(agent_id, str):
            return True
        a = unicodedata.normalize("NFKC", agent_id).casefold().translate(_CONFUSABLES)
        return any(_glob_to_re(p).fullmatch(a) for p in self.protected_agent_patterns)

    def roots_for(self, kind: str) -> tuple[str, ...]:
        return dict(self.allowed_roots).get(kind, ())


DEFAULT_POLICY = EvolutionPolicy()


# --- repo layer -------------------------------------------------------------------------------
def check_changeset_paths(paths: Iterable[str],
                          policy: EvolutionPolicy = DEFAULT_POLICY) -> tuple[tuple[str, str], ...]:
    """REPO layer (for CI on evolution-authored changesets): ``(path, reason)`` for every path
    that is protected or malformed. Empty tuple = clean. One violation fails the changeset."""
    bad: list[tuple[str, str]] = []
    for p in paths:
        try:
            policy.check_target(p)
        except ProtectedPathError as e:
            bad.append((str(p), str(e)))
    return tuple(bad)


def main(argv: list[str] | None = None) -> int:
    """``git diff --name-only | python -m aurora.evolution`` -> exit 1 on a violation."""
    args = sys.argv[1:] if argv is None else argv
    paths = args or [ln.rstrip("\r\n") for ln in sys.stdin if ln.strip()]
    bad = check_changeset_paths(paths)
    for p, why in bad:
        print(f"PROTECTED: {p}: {why}")
    return 1 if bad else 0


# --- DB layer contract + fake -----------------------------------------------------------------
@runtime_checkable
class ProtectedKeyStore(Protocol):
    """Contract the real database layer MUST implement: ``put``/``delete`` of a protected or
    non-canonical key is refused (ProtectedPathError) regardless of who the caller is."""
    def get(self, key: str) -> str | None: ...
    def put(self, key: str, value: str, *, actor: str) -> None: ...
    def delete(self, key: str, *, actor: str) -> None: ...


class GuardedInMemoryStore:
    """In-memory fake of the DB-layer contract. NOT the real enforcement (that is backend)."""

    def __init__(self, policy: EvolutionPolicy = DEFAULT_POLICY,
                 initial: Mapping[str, str] | None = None) -> None:
        self._policy = policy
        self._data: dict[str, str] = dict(initial or {})   # seed bypasses the guard (fixtures)
        self._lock = threading.Lock()
        self.write_log: list[tuple[str, str]] = []

    def get(self, key: str) -> str | None:
        try:
            return self._data.get(canonical_target(key))
        except ValueError:
            return None

    def put(self, key: str, value: str, *, actor: str) -> None:
        c = self._policy.check_target(key)
        if not isinstance(value, str):
            raise ProtectedPathError("value must be a string")
        with self._lock:
            self._data[c] = value
            self.write_log.append((actor, c))

    def delete(self, key: str, *, actor: str) -> None:
        c = self._policy.check_target(key)
        with self._lock:
            self._data.pop(c, None)
            self.write_log.append((actor, c))


# --- proposal -----------------------------------------------------------------------------------
class Stage(StrEnum):
    SHADOW = "shadow"
    CANARY = "canary"
    PROMOTED = "promoted"
    ROLLED_BACK = "rolled_back"


@dataclass(frozen=True)
class Change:
    kind: str          # "prompt" | "workflow" (anything else is refused)
    target: str        # repo path / store key, validated by the policy
    content: str


@dataclass(frozen=True)
class EvolutionProposal:
    proposal_id: str
    proposer: "str | Principal"
    tenant_id: str
    agent_id: str
    base_version: str
    candidate: AgentManifest           # the new agent version
    changes: tuple[Change, ...] = ()   # prompt / workflow content changes

    def digest(self) -> str:
        body = {"proposal_id": self.proposal_id, "proposer": normalize_principal(self.proposer),
                "tenant_id": self.tenant_id, "agent_id": self.agent_id,
                "base_version": self.base_version,
                "candidate": self.candidate.model_dump(mode="json"),
                "changes": [[c.kind, c.target, hashlib.sha256(
                    c.content.encode("utf-8", "surrogatepass")).hexdigest()]
                    for c in self.changes]}
        return "sha256:" + hashlib.sha256(json.dumps(
            body, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


@dataclass(frozen=True)
class EvolutionApproval:
    """A human's approval of ONE proposal digest."""
    proposal_id: str
    proposal_digest: str
    approver: "str | Principal"


@dataclass(frozen=True)
class StageReport:
    proposal_digest: str
    stage: str
    samples: int
    error_rate: float


@runtime_checkable
class StageMetricsSource(Protocol):
    """Independent metrics (never supplied by the proposer). Must raise or return a report
    bound to ``digest``/``stage``; anything else is treated as failure."""
    def report(self, proposal_id: str, digest: str, stage: str) -> StageReport: ...


def check_no_widening(base: AgentManifest, cand: AgentManifest) -> list[str]:
    r: list[str] = []
    if cand.autonomy_level.rank > base.autonomy_level.rank:
        r.append("evolution cannot raise autonomy_level")
    if cand.max_autonomy_level.rank > base.max_autonomy_level.rank:
        r.append("evolution cannot raise max_autonomy_level")
    extra = set(cand.tool_permissions) - set(base.tool_permissions)
    if extra:
        r.append(f"evolution cannot widen tool_permissions: {sorted(extra)}")
    bs, cs = base.security_policy, cand.security_policy
    if cs.network_access and not bs.network_access:
        r.append("evolution cannot enable network_access")
    if cs.secret_access and not bs.secret_access:
        r.append("evolution cannot enable secret_access")
    if _CLASSIFICATION_RANK[cs.data_classification] < _CLASSIFICATION_RANK[bs.data_classification]:
        r.append("evolution cannot lower data_classification")
    if cs.policy_version != bs.policy_version:
        r.append("evolution cannot change the security policy version")
    if _ISOLATION_RANK[cand.execution_environment.isolation] < \
            _ISOLATION_RANK[base.execution_environment.isolation]:
        r.append("evolution cannot weaken isolation")
    bl, cl = base.resource_limits, cand.resource_limits
    if (cl.max_depth > bl.max_depth or cl.max_steps > bl.max_steps
            or cl.timeout_seconds > bl.timeout_seconds or cl.cost_budget > bl.cost_budget
            or cand.timeout_seconds > base.timeout_seconds):
        r.append("evolution cannot widen resource limits")
    return r


def _vkey(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


@dataclass
class _Rec:
    proposal: EvolutionProposal
    digest: str
    proposer: str
    stage: Stage
    approval: EvolutionApproval | None = None
    previous: dict[str, str | None] = field(default_factory=dict)
    history: list[tuple[str, str]] = field(default_factory=list)


class EvolutionEngine:
    """Runtime layer. Every method fails closed: any refusal raises EvolutionRefused (or
    ProtectedPathError) and is audited; an unexpected error is never treated as success."""

    def __init__(self, *, registry: ManifestRegistry, store: ProtectedKeyStore, gate: TrustGate,
                 metrics: StageMetricsSource, audit: TrustEvidenceLog,
                 policy: EvolutionPolicy = DEFAULT_POLICY,
                 ledger: DecisionLedgerStore | None = None) -> None:
        self._registry, self._store, self._gate = registry, store, gate
        self._metrics, self._audit = metrics, audit
        self._policy = policy
        self._pinned = policy.digest()
        self._ledger = ledger if ledger is not None else InMemoryDecisionLedger()
        self._recs: dict[str, _Rec] = {}
        self._lock = threading.RLock()

    # --- helpers
    def _log(self, kind: str, **payload: Any) -> None:
        self._audit.append("evolution." + kind, payload)   # an audit failure propagates: fail closed

    def _refuse(self, kind: str, pid: str, reasons: list[str]) -> EvolutionRefused:
        self._log(kind + "_refused", proposal_id=pid, reasons=reasons)
        return EvolutionRefused(reasons)

    def _check_policy_intact(self) -> None:
        if self._policy.digest() != self._pinned:
            raise EvolutionRefused(["evolution policy changed at runtime; engine halted"])

    @staticmethod
    def _human(actor: object, what: str, reasons: list[str]) -> str | None:
        if not actor or is_agent_principal(actor):
            reasons.append(f"{what} must be a human principal (agents cannot drive evolution)")
            return None
        return normalize_principal(actor)  # type: ignore[arg-type]

    def _rec(self, pid: object) -> _Rec:
        rec = self._recs.get(pid) if isinstance(pid, str) else None
        if rec is None:
            raise EvolutionRefused(["unknown proposal"])
        return rec

    def stage(self, proposal_id: str) -> Stage:
        return self._rec(proposal_id).stage

    # --- submit (-> shadow)
    def submit(self, p: EvolutionProposal) -> Stage:
        with self._lock:
            self._check_policy_intact()
            pid = p.proposal_id if isinstance(getattr(p, "proposal_id", None), str) else "?"
            reasons = self._validate(p)
            if reasons:
                raise self._refuse("submit", pid, reasons)
            digest = p.digest()
            self._log("submitted", proposal_id=pid, digest=digest,
                      proposer=normalize_principal(p.proposer), agent=p.agent_id,
                      base=p.base_version, candidate=p.candidate.version)
            try:
                self._registry.register(p.candidate, ENGINE_PRINCIPAL)
                self._registry.validate(p.candidate.id, p.candidate.version, ENGINE_PRINCIPAL)
            except (RegistryError, ValueError, LookupError) as e:
                raise self._refuse("submit", pid, [f"registry refused candidate: {e}"]) from None
            self._recs[pid] = _Rec(p, digest, normalize_principal(p.proposer), Stage.SHADOW,
                                   history=[(Stage.SHADOW.value, ENGINE_PRINCIPAL)])
            return Stage.SHADOW

    def _validate(self, p: EvolutionProposal) -> list[str]:
        r: list[str] = []
        pol = self._policy
        try:
            if not isinstance(p, EvolutionProposal):
                return ["not an EvolutionProposal"]
            if not isinstance(p.proposal_id, str) or not _ID.fullmatch(p.proposal_id):
                r.append("invalid proposal_id")
            elif p.proposal_id in self._recs:
                r.append("proposal_id already used")
            if not p.proposer or not isinstance(p.proposer, (str, Principal)):
                r.append("proposer is required")
            if not isinstance(p.tenant_id, str) or not p.tenant_id:
                r.append("tenant_id is required")
            if not isinstance(p.candidate, AgentManifest):
                return r + ["candidate must be an AgentManifest"]
            if p.candidate.id != p.agent_id:
                r.append("candidate id does not match agent_id")
            if pol.is_protected_agent(p.agent_id) or pol.is_protected_agent(p.candidate.id):
                r.append(f"agent is protected from evolution: {p.agent_id}")
            if not isinstance(p.changes, tuple):
                return r + ["changes must be a tuple"]
            seen: set[str] = set()
            for ch in p.changes:
                if not isinstance(ch, Change) or ch.kind not in ("prompt", "workflow"):
                    r.append(f"change kind not allowed (only prompt/workflow): "
                             f"{getattr(ch, 'kind', ch)!r}")
                    continue
                try:
                    c = pol.check_target(ch.target)
                except ProtectedPathError as e:
                    r.append(str(e))
                    continue
                if not any(c.startswith(root) for root in pol.roots_for(ch.kind)):
                    r.append(f"target outside allowed roots for {ch.kind}: {c}")
                if c in seen:
                    r.append(f"duplicate target: {c}")
                seen.add(c)
                if not isinstance(ch.content, str) or \
                        len(ch.content.encode("utf-8", "surrogatepass")) > pol.max_content_bytes:
                    r.append(f"invalid or oversized content for {c}")
            try:
                base = self._registry.get(p.agent_id, p.base_version)
                if self._registry.state(p.agent_id, p.base_version) != AgentState.ACTIVE:
                    r.append("base version is not ACTIVE")
                else:
                    r.extend(check_no_widening(base, p.candidate))
                if _vkey(p.candidate.version) <= _vkey(p.base_version):
                    r.append("candidate version must be greater than the base version")
            except LookupError:
                r.append("unknown base agent version")
        except Exception as e:   # malformed proposal => refuse, never crash open
            r.append(f"malformed proposal: {type(e).__name__}")
        return r

    # --- stage gates
    def _stage_report(self, rec: _Rec, stage: str, minimum: int) -> list[str]:
        try:
            rep = self._metrics.report(rec.proposal.proposal_id, rec.digest, stage)
        except Exception:
            return [f"{stage} metrics unavailable (fail closed)"]
        if not isinstance(rep, StageReport) or rep.proposal_digest != rec.digest \
                or rep.stage != stage:
            return [f"{stage} report is not bound to this proposal/stage"]
        r: list[str] = []
        if not isinstance(rep.samples, int) or isinstance(rep.samples, bool) \
                or rep.samples < minimum:
            r.append(f"{stage}: not enough samples")
        if not isinstance(rep.error_rate, (int, float)) or isinstance(rep.error_rate, bool) \
                or not (0 <= rep.error_rate <= self._policy.max_error_rate):
            r.append(f"{stage}: error rate above threshold or invalid")
        return r

    def advance_to_canary(self, proposal_id: str, actor: "str | Principal") -> Stage:
        with self._lock:
            self._check_policy_intact()
            rec = self._rec(proposal_id)
            r: list[str] = []
            who = self._human(actor, "actor", r)
            if rec.stage != Stage.SHADOW:
                r.append(f"canary requires SHADOW stage, proposal is {rec.stage.value}")
            if not r:
                r += self._stage_report(rec, "shadow", self._policy.shadow_min_samples)
            if r:
                raise self._refuse("canary", proposal_id, r)
            self._log("canary", proposal_id=proposal_id, actor=who, digest=rec.digest)
            rec.stage = Stage.CANARY
            rec.history.append((Stage.CANARY.value, who or ""))
            return rec.stage

    def record_approval(self, approval: EvolutionApproval) -> None:
        with self._lock:
            self._check_policy_intact()
            pid = getattr(approval, "proposal_id", "?")
            rec = self._rec(pid)
            r: list[str] = []
            who = self._human(getattr(approval, "approver", None), "approver", r)
            if rec.stage not in (Stage.SHADOW, Stage.CANARY):
                r.append("proposal is not awaiting approval")
            if approval.proposal_digest != rec.digest:
                r.append("approval is for a different proposal digest")
            if who is not None and who == rec.proposer:
                r.append("approver must differ from the proposer (separation of duties)")
            if r:
                raise self._refuse("approval", pid, r)
            self._log("approved", proposal_id=pid, approver=who, digest=rec.digest)
            rec.approval = approval

    def _check_verdict(self, rec: _Rec, approver: str, verdict: GateDecision | None) -> list[str]:
        p = rec.proposal
        if verdict is None:
            try:
                verdict = self._gate.evaluate_sync(VerificationRequest(
                    subject_digest=rec.digest, subject_kind=SUBJECT_KIND, tenant_id=p.tenant_id,
                    policy_version=p.candidate.security_policy.policy_version,
                    producer_principals=(rec.proposer,), approver=approver))
            except Exception:
                return ["verifier unavailable or errored (fail closed)"]
        r: list[str] = []
        try:
            if not self._gate.verify_decision(verdict):
                return ["verdict is forged, stale or not issued by this gate"]
            if verdict.verdict != Verdict.ALLOW or not verdict.allowed:
                r.append("verdict is not ALLOW")
            if verdict.subject_digest != rec.digest:
                r.append("verdict is for a different proposal digest")
            if verdict.subject_kind != SUBJECT_KIND or verdict.tenant_id != p.tenant_id:
                r.append("verdict is for a different subject kind or tenant")
            if verdict.approver is None or normalize_principal(verdict.approver) != approver:
                r.append("verdict was issued for a different approver")
            if r:
                return r
            if self._gate.consume_decision(verdict, self._ledger) != ConsumeResult.CONSUMED:
                r.append("verdict already used, expired or not consumable")
        except Exception:
            return ["verdict check failed (fail closed)"]
        return r

    def promote(self, proposal_id: str, actor: "str | Principal",
                verdict: GateDecision | None = None) -> Stage:
        """Needs: CANARY stage, passing canary report, recorded human approval for this exact
        digest, and an ALLOW verdict for this exact digest (obtained here unless supplied).
        NOTE: uses ``TrustGate.evaluate_sync`` -> call from a thread without a running loop
        (inside one it fails closed)."""
        with self._lock:
            self._check_policy_intact()
            rec = self._rec(proposal_id)
            r: list[str] = []
            who = self._human(actor, "actor", r)
            if rec.stage != Stage.CANARY:
                r.append(f"promotion requires CANARY stage, proposal is {rec.stage.value}")
            approver = ""
            if rec.approval is None:
                r.append("promotion requires a recorded human approval")
            else:
                approver = normalize_principal(rec.approval.approver)
                if rec.approval.proposal_digest != rec.digest:
                    r.append("approval is for a different proposal digest")
                if not approver or approver == rec.proposer \
                        or is_agent_principal(rec.approval.approver):
                    r.append("approver is not valid")
            if not r:
                r += self._stage_report(rec, "canary", self._policy.canary_min_samples)
            if not r:
                r += self._check_verdict(rec, approver, verdict)
            if r:
                raise self._refuse("promote", proposal_id, r)
            self._apply(rec, who or "", approver)
            return rec.stage

    def _apply(self, rec: _Rec, who: str, approver: str) -> None:
        p = rec.proposal
        cid, cver, bver = p.candidate.id, p.candidate.version, p.base_version
        self._log("promote_authorized", proposal_id=p.proposal_id, actor=who, approver=approver,
                  digest=rec.digest)
        previous: dict[str, str | None] = {}
        try:
            for ch in p.changes:
                key = self._policy.check_target(ch.target)       # runtime-layer re-check
                previous[key] = self._store.get(key)
                self._store.put(key, ch.content, actor=ENGINE_PRINCIPAL)
            self._registry.approve(cid, cver, approver)
            self._registry.activate(cid, cver, approver)
            self._registry.suspend(cid, bver, approver)
        except Exception as e:
            self._revert_promotion(cid, cver, bver, approver, previous)
            raise self._refuse("promote", p.proposal_id,
                               [f"promotion failed and was reverted: {type(e).__name__}: {e}"]) \
                from None
        rec.previous = previous
        rec.stage = Stage.PROMOTED
        rec.history.append((Stage.PROMOTED.value, who))
        self._log("promoted", proposal_id=p.proposal_id, digest=rec.digest, version=cver)

    def _revert_promotion(self, cid: str, cver: str, bver: str, actor: str,
                          previous: dict[str, str | None]) -> None:
        try:
            if self._registry.state(cid, cver) == AgentState.ACTIVE:
                self._registry.suspend(cid, cver, actor)
            if self._registry.state(cid, bver) == AgentState.SUSPENDED:
                self._registry.activate(cid, bver, actor)
        except Exception:
            self._log("revert_incomplete", agent=cid, candidate=cver, base=bver)
        self._restore_content(previous)

    def _restore_content(self, previous: dict[str, str | None]) -> None:
        for key, old in previous.items():
            if old is None:
                self._store.delete(key, actor=ENGINE_PRINCIPAL)
            else:
                self._store.put(key, old, actor=ENGINE_PRINCIPAL)

    def rollback(self, proposal_id: str, actor: "str | Principal", reason: str = "") -> Stage:
        """Before promotion: retire the candidate. After promotion: restore the previous agent
        version (ACTIVE again), restore prior prompt/workflow content, retire the candidate."""
        with self._lock:
            self._check_policy_intact()
            rec = self._rec(proposal_id)
            r: list[str] = []
            who = self._human(actor, "actor", r)
            if rec.stage == Stage.ROLLED_BACK:
                r.append("already rolled back")
            if r:
                raise self._refuse("rollback", proposal_id, r)
            p = rec.proposal
            cid, cver, bver = p.candidate.id, p.candidate.version, p.base_version
            self._log("rollback", proposal_id=proposal_id, actor=who, reason=reason,
                      from_stage=rec.stage.value)
            try:
                if rec.stage == Stage.PROMOTED:
                    self._registry.activate(cid, bver, who or "")
                    self._registry.suspend(cid, cver, who or "")
                    self._restore_content(rec.previous)
                self._registry.deprecate(cid, cver, who or "")
            except Exception as e:
                self._log("rollback_failed", proposal_id=proposal_id, error=type(e).__name__)
                raise
            rec.stage = Stage.ROLLED_BACK
            rec.history.append((Stage.ROLLED_BACK.value, who or ""))
            return rec.stage


if __name__ == "__main__":
    raise SystemExit(main())
