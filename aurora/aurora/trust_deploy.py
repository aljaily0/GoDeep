"""Phase 7 trust & deployment kernel: attestation verification, deploy gate, secrets port,
restore-drill evidence. In-process, port-based, no external service and no new dependency.

WHAT IS REAL vs FAKE (see docs/TRUST_DEPLOY_PHASE7.md):
  * Real and tested: all gate logic (fail-closed verification, provenance/SBOM binding, stage
    order, separation of duties, time-bounded audited break-glass, rollback, evidence chain).
  * Test-grade: ``HmacTestSigner`` is a SYMMETRIC HMAC-SHA256 stand-in for a signature scheme.
    aurora has no asymmetric-crypto dependency, so this is NOT Cosign/sigstore and offers no
    public verifiability. Production verification belongs behind ``SignatureVerifier``
    (see ``trust_adapters.CosignCliVerifier``, integration-tested locally).
  * Fakes: ``InMemoryDeployTarget``, ``InMemorySecretStore``.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

from .contracts import PromotionDecision, utc_now
from .ports import DecisionLedgerStore, InMemoryDecisionLedger
from .principals import is_agent_principal, normalize_principal
from .release import ReleaseController, ReleaseResult, ReleaseState

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
STAGES = ("staging", "canary", "prod")


def sha256_digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


# --- secrets port (Vault-shaped) ----------------------------------------------------------
class SecretStoreError(RuntimeError):
    pass


class SecretValue:
    """Holds a secret; repr/str/json never show it. Only ``reveal()`` returns the value."""
    __slots__ = ("_v",)

    def __init__(self, value: str) -> None:
        self._v = value

    def reveal(self) -> str:
        return self._v

    def __repr__(self) -> str:
        return "SecretValue(***)"

    __str__ = __repr__


@runtime_checkable
class SecretStore(Protocol):
    def get(self, path: str, *, principal: str) -> SecretValue: ...


class InMemorySecretStore:
    """Fake Vault KV. Deny by default: a principal needs an ACL path prefix. The access log
    records principal, path and outcome only - never a value."""

    def __init__(self, secrets: Mapping[str, str], acl: Mapping[str, tuple[str, ...]]) -> None:
        self._secrets = dict(secrets)
        self._acl = {normalize_principal(k): tuple(v) for k, v in acl.items()}
        self.access_log: list[dict[str, str]] = []

    def get(self, path: str, *, principal: str) -> SecretValue:
        who = normalize_principal(principal)
        allowed = any(path.startswith(p) for p in self._acl.get(who, ()))
        outcome = "granted" if allowed and path in self._secrets else "denied"
        self.access_log.append({"principal": who, "path": path, "outcome": outcome})
        if outcome != "granted":
            raise SecretStoreError("secret access denied or not found")
        return SecretValue(self._secrets[path])


# --- signature port + test signer -------------------------------------------------------
@runtime_checkable
class SignatureVerifier(Protocol):
    def verify(self, key_id: str, payload: bytes, signature: str) -> bool: ...


class HmacTestSigner:
    """TEST-GRADE symmetric signer/verifier (HMAC-SHA256). Holder of the key can forge."""

    def __init__(self, keys: Mapping[str, bytes], revoked: frozenset[str] = frozenset()) -> None:
        self._keys = dict(keys)
        self.revoked = set(revoked)

    def sign(self, key_id: str, payload: bytes) -> str:
        return hmac.new(self._keys[key_id], payload, hashlib.sha256).hexdigest()

    def verify(self, key_id: str, payload: bytes, signature: str) -> bool:
        key = self._keys.get(key_id)
        if key is None or key_id in self.revoked or not isinstance(signature, str):
            return False
        return hmac.compare_digest(self.sign(key_id, payload), signature)


# --- attestation ------------------------------------------------------------------------
@dataclass(frozen=True)
class Provenance:
    builder_id: str
    source_ref: str
    source_commit: str
    subject_digest: str
    build_type: str = "aurora/ci"


@dataclass(frozen=True)
class Sbom:
    subject_digest: str
    content: bytes
    digest: str          # sha256 of ``content`` as claimed by the producer


@dataclass(frozen=True)
class ArtifactAttestation:
    artifact_digest: str
    key_id: str
    signature: str
    provenance: Provenance | None
    sbom: Sbom | None


def attestation_payload(digest: str, provenance: Provenance | None, sbom: Sbom | None) -> bytes:
    return _canon({"subject": digest,
                   "provenance": asdict(provenance) if provenance else None,
                   "sbom_digest": sbom.digest if sbom else None,
                   "sbom_subject": sbom.subject_digest if sbom else None})


def make_attestation(signer: HmacTestSigner, key_id: str, digest: str,
                     provenance: Provenance | None, sbom: Sbom | None) -> ArtifactAttestation:
    sig = signer.sign(key_id, attestation_payload(digest, provenance, sbom))
    return ArtifactAttestation(digest, key_id, sig, provenance, sbom)


@dataclass(frozen=True)
class AttestationPolicy:
    trusted_builders: frozenset[str]
    allowed_source_refs: frozenset[str]
    require_sbom: bool = True


@dataclass(frozen=True)
class VerificationOutcome:
    ok: bool
    reasons: tuple[str, ...] = ()


@runtime_checkable
class AttestationVerifier(Protocol):
    def verify(self, attestation: ArtifactAttestation | None,
               expected_digest: str) -> VerificationOutcome: ...


class AttestationChecker:
    """Signature + SLSA-style provenance + SBOM checks. Every failure is a reason; any reason
    means not ok. A missing attestation is never ok."""

    def __init__(self, signatures: SignatureVerifier, policy: AttestationPolicy) -> None:
        self.signatures = signatures
        self.policy = policy

    def verify(self, attestation: ArtifactAttestation | None,
               expected_digest: str) -> VerificationOutcome:
        r: list[str] = []
        if not isinstance(expected_digest, str) or not _DIGEST.fullmatch(expected_digest):
            return VerificationOutcome(False, ("artifact digest is malformed",))
        if attestation is None:
            return VerificationOutcome(False, ("artifact is unsigned (no attestation)",))
        if attestation.artifact_digest != expected_digest:
            r.append("attestation subject digest does not match the artifact")
        if not attestation.signature:
            r.append("artifact is unsigned")
        elif not self.signatures.verify(
                attestation.key_id,
                attestation_payload(attestation.artifact_digest, attestation.provenance,
                                    attestation.sbom),
                attestation.signature):
            r.append("signature verification failed (tampered, wrong or revoked key)")
        p = attestation.provenance
        if p is None:
            r.append("provenance is missing")
        else:
            if p.subject_digest != expected_digest:
                r.append("provenance subject digest does not match the artifact")
            if p.builder_id not in self.policy.trusted_builders:
                r.append("provenance builder is not trusted")
            if p.source_ref not in self.policy.allowed_source_refs:
                r.append("provenance source ref is not allowed")
        s = attestation.sbom
        if s is None:
            if self.policy.require_sbom:
                r.append("SBOM is missing")
        else:
            if s.subject_digest != expected_digest:
                r.append("SBOM subject digest does not match the artifact")
            if sha256_digest(s.content) != s.digest:
                r.append("SBOM content does not match its digest")
        return VerificationOutcome(not r, tuple(r))


class FailClosedVerifier:
    """Wraps any verifier: exception, timeout or a non-``VerificationOutcome`` result => deny."""

    def __init__(self, inner: AttestationVerifier, timeout_seconds: float = 5.0) -> None:
        self.inner = inner
        self.timeout_seconds = timeout_seconds

    def verify(self, attestation: ArtifactAttestation | None,
               expected_digest: str) -> VerificationOutcome:
        box: dict[str, Any] = {}

        def run() -> None:
            try:
                box["v"] = self.inner.verify(attestation, expected_digest)
            except BaseException as exc:     # noqa: BLE001 - fail closed on anything
                box["e"] = type(exc).__name__

        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(self.timeout_seconds)
        if t.is_alive():
            return VerificationOutcome(False, ("verifier timed out; denied (fail closed)",))
        if "e" in box:
            return VerificationOutcome(False, (f"verifier unavailable ({box['e']}); "
                                               "denied (fail closed)",))
        v = box.get("v")
        if not isinstance(v, VerificationOutcome):
            return VerificationOutcome(False, ("verifier returned an invalid result; denied",))
        return v


@dataclass(frozen=True)
class PolicyBundle:
    version: str
    content: bytes
    key_id: str
    signature: str


def sign_policy_bundle(signer: HmacTestSigner, key_id: str, version: str,
                       content: bytes) -> PolicyBundle:
    return PolicyBundle(version, content, key_id,
                        signer.sign(key_id, _policy_payload(version, content)))


def _policy_payload(version: str, content: bytes) -> bytes:
    return _canon({"policy_version": version, "content_digest": sha256_digest(content)})


def verify_policy_bundle(bundle: PolicyBundle | None,
                         signatures: SignatureVerifier) -> VerificationOutcome:
    if bundle is None:
        return VerificationOutcome(False, ("policy bundle is missing",))
    try:
        ok = signatures.verify(bundle.key_id, _policy_payload(bundle.version, bundle.content),
                               bundle.signature)
    except Exception as exc:                 # noqa: BLE001
        return VerificationOutcome(False, (f"policy verifier unavailable ({type(exc).__name__})",))
    return VerificationOutcome(ok is True, () if ok is True else
                               ("policy bundle signature invalid (unsigned or tampered)",))


# --- evidence chain ---------------------------------------------------------------------
class TrustEvidenceLog:
    """Append-only in-memory hash chain of trust events (deploy decisions, break-glass, drills).
    Payloads are JSON-canonicalised; ``SecretValue`` renders as ``SecretValue(***)``."""

    def __init__(self, clock: Callable[[], datetime] = utc_now) -> None:
        self._clock = clock
        self.entries: list[dict[str, Any]] = []

    def append(self, kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        prev = self.entries[-1]["entry_hash"] if self.entries else "0" * 64
        body = {"seq": len(self.entries), "kind": kind, "at": self._clock().isoformat(),
                "payload": json.loads(_canon(dict(payload))), "previous_hash": prev}
        body["entry_hash"] = hashlib.sha256(_canon(body)).hexdigest()
        self.entries.append(body)
        return body

    def verify_chain(self) -> bool:
        prev = "0" * 64
        for i, e in enumerate(self.entries):
            e = dict(e)
            claimed = e.pop("entry_hash", None)
            if e.get("previous_hash") != prev or e.get("seq") != i \
                    or hashlib.sha256(_canon(e)).hexdigest() != claimed:
                return False
            prev = claimed
        return True


# --- deploy target port + fake ---------------------------------------------------------
@runtime_checkable
class DeployTarget(Protocol):
    def deploy(self, stage: str, digest: str) -> None: ...
    def rollback(self, stage: str, to_digest: str | None) -> None: ...


class InMemoryDeployTarget:
    def __init__(self) -> None:
        self.current: dict[str, str | None] = {}
        self.calls: list[tuple[str, str, str | None]] = []
        self.fail_on_deploy = False

    def deploy(self, stage: str, digest: str) -> None:
        self.calls.append(("deploy", stage, digest))
        if self.fail_on_deploy:
            raise RuntimeError("target unavailable")
        self.current[stage] = digest

    def rollback(self, stage: str, to_digest: str | None) -> None:
        self.calls.append(("rollback", stage, to_digest))
        self.current[stage] = to_digest


# --- deploy gate ------------------------------------------------------------------------
@dataclass(frozen=True)
class BreakGlassGrant:
    grant_id: str
    granted_by: str
    reason: str
    issued_at: datetime
    expires_at: datetime
    stages: frozenset[str] = frozenset({"prod"})


@dataclass(frozen=True)
class DeployRequest:
    stage: str
    artifact_digest: str
    attestation: ArtifactAttestation | None
    author: str
    approver: str | None = None
    break_glass: BreakGlassGrant | None = None


@dataclass(frozen=True)
class DeployResult:
    allowed: bool
    stage: str
    artifact_digest: str
    reasons: tuple[str, ...] = ()
    break_glass_used: bool = False


@dataclass
class _Release:
    digest: str
    attestation: ArtifactAttestation


class DeploymentPipeline:
    """staging -> canary -> prod gate. Artifact verification is mandatory at every stage and
    in every path (including break-glass and rollback); any verifier failure denies."""

    def __init__(self, *, verifier: AttestationVerifier, target: DeployTarget,
                 log: TrustEvidenceLog | None = None,
                 ledger: DecisionLedgerStore | None = None,
                 policy_bundle: PolicyBundle | None = None,
                 policy_signatures: SignatureVerifier | None = None,
                 clock: Callable[[], datetime] = utc_now,
                 break_glass_max_seconds: float = 3600.0,
                 verifier_timeout_seconds: float = 5.0) -> None:
        self.verifier = FailClosedVerifier(verifier, verifier_timeout_seconds)
        self.target = target
        self.clock = clock
        self.log = log or TrustEvidenceLog(clock)
        self.ledger = ledger or InMemoryDecisionLedger(clock)
        self.policy_bundle = policy_bundle
        self.policy_signatures = policy_signatures
        self.break_glass_max_seconds = break_glass_max_seconds
        self.history: dict[str, list[_Release]] = {s: [] for s in STAGES}

    # -- helpers
    def _deny(self, req: DeployRequest, reasons: list[str], bg: bool = False) -> DeployResult:
        self.log.append("deploy_denied", {"stage": req.stage, "digest": req.artifact_digest,
                                          "author": req.author, "reasons": reasons,
                                          "break_glass": bg})
        return DeployResult(False, req.stage, req.artifact_digest, tuple(reasons), bg)

    def current(self, stage: str) -> str | None:
        h = self.history.get(stage) or []
        return h[-1].digest if h else None

    def _check_break_glass(self, req: DeployRequest) -> list[str]:
        g, now, r = req.break_glass, self.clock(), []
        assert g is not None
        if not g.reason or len(g.reason.strip()) < 10:
            r.append("break-glass requires a substantive reason")
        try:
            if g.issued_at.tzinfo is None or g.expires_at.tzinfo is None:
                return [*r, "break-glass grant times must be timezone-aware"]
            if g.expires_at <= g.issued_at:
                r.append("break-glass grant window is invalid")
            elif g.expires_at - g.issued_at > timedelta(seconds=self.break_glass_max_seconds):
                r.append("break-glass grant exceeds the maximum duration")
            if not g.issued_at <= now < g.expires_at:
                r.append("break-glass grant is not currently valid (expired or not yet active)")
        except TypeError:
            return [*r, "break-glass grant times are invalid"]
        if req.stage not in g.stages:
            r.append("break-glass grant does not cover this stage")
        if is_agent_principal(g.granted_by):
            r.append("break-glass cannot be granted by an agent")
        elif normalize_principal(g.granted_by) == normalize_principal(req.author):
            r.append("break-glass grantor must not be the artifact author")
        return r

    def _authorize(self, req: DeployRequest) -> DeployResult:
        r: list[str] = []
        if req.stage not in STAGES:
            return self._deny(req, ["unknown stage"])
        # 1. artifact verification: mandatory everywhere, never waivable
        v = self.verifier.verify(req.attestation, req.artifact_digest)
        r.extend(v.reasons if not v.ok else [])
        if self.policy_bundle is not None:
            pv = verify_policy_bundle(self.policy_bundle, self.policy_signatures
                                      or _DenyAll())
            r.extend(pv.reasons)
        # 2. author must be a non-agent identity
        if is_agent_principal(req.author):
            r.append("author must be a non-agent principal")
        # 3. approval / break-glass
        bg = req.break_glass is not None
        if bg:
            r.extend(self._check_break_glass(req))
        else:
            if req.approver is None:
                r.append("approver is required")
            elif is_agent_principal(req.approver):
                r.append("approver must be a non-agent principal")
            elif normalize_principal(req.approver) == normalize_principal(req.author):
                r.append("separation of duties: approver must differ from author")
        # 4. stage order (break-glass waives order only)
        order = {"canary": "staging", "prod": "canary"}
        need = order.get(req.stage)
        if need and not bg and self.current(need) != req.artifact_digest:
            r.append(f"digest has not been deployed to {need} first")
        if r:
            return self._deny(req, r, bg)
        if bg:   # single use per (grant, stage); consuming is the last gate before the action
            g = req.break_glass
            if self.ledger.consume(f"break-glass:{g.grant_id}:{req.stage}", g.expires_at) is not True:
                return self._deny(req, ["break-glass grant already used or expired"], True)
        return DeployResult(True, req.stage, req.artifact_digest, (), bg)

    def deploy(self, req: DeployRequest) -> DeployResult:
        res = self._authorize(req)
        if not res.allowed:
            return res
        try:
            self.target.deploy(req.stage, req.artifact_digest)
        except Exception as exc:    # noqa: BLE001
            return self._deny(req, [f"deploy target failed: {type(exc).__name__}"],
                              res.break_glass_used)
        assert req.attestation is not None
        self.history[req.stage].append(_Release(req.artifact_digest, req.attestation))
        if res.break_glass_used:
            g = req.break_glass
            self.log.append("break_glass_used", {
                "grant_id": g.grant_id, "granted_by": g.granted_by, "reason": g.reason,
                "stage": req.stage, "digest": req.artifact_digest, "author": req.author,
                "expires_at": g.expires_at.isoformat()})
        self.log.append("deploy_allowed", {
            "stage": req.stage, "digest": req.artifact_digest, "author": req.author,
            "approver": req.approver, "break_glass": res.break_glass_used})
        return res

    def rollback(self, stage: str, requested_by: str) -> DeployResult:
        """Roll ``stage`` back to its previous release, re-verifying that release first."""
        probe = DeployRequest(stage, self.current(stage) or "", None, requested_by)
        h = self.history.get(stage) or []
        reasons: list[str] = []
        if is_agent_principal(requested_by):
            reasons.append("rollback must be requested by a non-agent principal")
        if len(h) < 2:
            reasons.append("no previous verified release to roll back to")
        if reasons:
            return self._deny(probe, reasons)
        prev = h[-2]
        v = self.verifier.verify(prev.attestation, prev.digest)
        if not v.ok:
            return self._deny(DeployRequest(stage, prev.digest, None, requested_by),
                              ["previous release failed re-verification", *v.reasons])
        try:
            self.target.rollback(stage, prev.digest)
        except Exception as exc:    # noqa: BLE001
            return self._deny(probe, [f"rollback target failed: {type(exc).__name__}"])
        failed = h.pop()
        self.log.append("rollback_completed", {"stage": stage, "from": failed.digest,
                                               "to": prev.digest, "requested_by": requested_by})
        return DeployResult(True, stage, prev.digest)

    def release_via_controller(self, controller: ReleaseController, request: DeployRequest,
                               evidence: Any, approval: Any, *, action: str,
                               read_metrics: Callable[[str], Any], tenant_id: str | None = None,
                               trust_decision: Any = None) -> ReleaseResult:
        """Run the existing ``ReleaseController`` (canary health, rollback, audit) with this
        gate wrapped around every deploy callback, so canary and prod each re-verify the
        attestation. ``request.stage`` is ignored; ``staging`` must already hold the digest
        (or ``request.break_glass`` covers canary and prod)."""
        d = request.artifact_digest

        def mk(stage: str) -> DeployRequest:
            return DeployRequest(stage, d, request.attestation, request.author,
                                 request.approver, request.break_glass)

        def canary(digest: str, percent: int) -> None:
            res = self.deploy(mk("canary"))
            if not res.allowed:
                raise PermissionError("; ".join(res.reasons))

        def promote(digest: str) -> None:
            res = self.deploy(mk("prod"))
            if not res.allowed:
                raise PermissionError("; ".join(res.reasons))

        def rollback(digest: str) -> None:
            h = self.history["canary"]
            if len(h) >= 2:
                self.rollback("canary", request.author)
            else:
                self.target.rollback("canary", None)
                if h and h[-1].digest == digest:
                    h.pop()
                self.log.append("canary_withdrawn", {"digest": digest})

        if request.break_glass is not None:
            return self._break_glass_release_unsupported(d)
        first = self._authorize(mk("canary"))     # dry run: no break-glass, nothing consumed
        if not first.allowed:
            return ReleaseResult(ReleaseState.BLOCKED, d, PromotionDecision(
                allowed=False, reasons=list(first.reasons), artifact_digest=d))
        return controller.release(d, evidence, approval, action=action, deploy_canary=canary,
                                  read_metrics=read_metrics, promote=promote, rollback=rollback,
                                  trust_decision=trust_decision, tenant_id=tenant_id)

    @staticmethod
    def _break_glass_release_unsupported(d: str) -> ReleaseResult:
        return ReleaseResult(ReleaseState.BLOCKED, d, PromotionDecision(
            allowed=False, artifact_digest=d, reasons=[
                "break-glass is not supported through the canary ReleaseController path; "
                "use DeploymentPipeline.deploy directly (audited, verification still enforced)"]))


class _DenyAll:
    def verify(self, key_id: str, payload: bytes, signature: str) -> bool:
        return False


# --- DR restore evidence ----------------------------------------------------------------
@dataclass(frozen=True)
class RestoreDrillEvidence:
    drill_id: str
    kind: str                         # "pitr"
    source_instance: str
    restored_instance: str            # must differ from source: never restore over the source
    backup_id: str
    target_time: datetime             # PITR recovery point requested
    recovered_to_time: datetime       # point the restore actually reached
    started_at: datetime
    finished_at: datetime
    source_checksums: Mapping[str, str] = field(default_factory=dict)
    restored_checksums: Mapping[str, str] = field(default_factory=dict)
    performed_by: str = ""
    reviewed_by: str = ""

    def canonical_hash(self) -> str:
        d = asdict(self)
        return hashlib.sha256(_canon(d)).hexdigest()


@dataclass(frozen=True)
class DrillPolicy:
    max_rpo_seconds: float = 300.0     # |target_time - recovered_to_time|
    max_rto_seconds: float = 3600.0    # finished - started
    min_checks: int = 1


def verify_restore_evidence(ev: RestoreDrillEvidence, policy: DrillPolicy) -> VerificationOutcome:
    r: list[str] = []
    for name in ("drill_id", "kind", "source_instance", "restored_instance", "backup_id",
                 "performed_by", "reviewed_by"):
        if not getattr(ev, name):
            r.append(f"evidence field missing: {name}")
    if ev.kind and ev.kind != "pitr":
        r.append("unsupported drill kind")
    if ev.source_instance and ev.source_instance == ev.restored_instance:
        r.append("restore target must differ from the source instance")
    if ev.performed_by and ev.reviewed_by and \
            normalize_principal(ev.performed_by) == normalize_principal(ev.reviewed_by):
        r.append("separation of duties: reviewer must differ from the performer")
    try:
        if ev.finished_at < ev.started_at:
            r.append("finished_at precedes started_at")
        elif (ev.finished_at - ev.started_at).total_seconds() > policy.max_rto_seconds:
            r.append("RTO exceeded")
        if abs((ev.target_time - ev.recovered_to_time).total_seconds()) > policy.max_rpo_seconds:
            r.append("RPO exceeded (recovered point too far from target)")
        if ev.recovered_to_time > ev.finished_at or ev.target_time > ev.started_at:
            r.append("evidence timeline is inconsistent")
    except TypeError:
        r.append("evidence timestamps are invalid (naive vs aware)")
    if len(ev.source_checksums) < policy.min_checks:
        r.append("too few integrity checks recorded")
    elif dict(ev.source_checksums) != dict(ev.restored_checksums):
        r.append("restored checksums do not match the source")
    return VerificationOutcome(not r, tuple(r))


class RestoreEvidenceRecorder:
    """Verifies drill evidence and records the outcome in the evidence chain. Accepted drill
    ids are consumed in the decision ledger so one drill cannot be recorded twice."""

    def __init__(self, log: TrustEvidenceLog, ledger: DecisionLedgerStore | None = None,
                 policy: DrillPolicy | None = None) -> None:
        self.log = log
        self.ledger = ledger or InMemoryDecisionLedger()
        self.policy = policy or DrillPolicy()

    def record(self, ev: RestoreDrillEvidence) -> VerificationOutcome:
        out = verify_restore_evidence(ev, self.policy)
        reasons = list(out.reasons)
        if out.ok and self.ledger.consume(f"restore-drill:{ev.drill_id}") is not True:
            reasons.append("drill evidence already recorded")
        self.log.append("dr_restore_drill", {
            "drill_id": ev.drill_id, "accepted": not reasons, "reasons": reasons,
            "evidence_hash": ev.canonical_hash(), "kind": ev.kind,
            "performed_by": ev.performed_by, "reviewed_by": ev.reviewed_by})
        return VerificationOutcome(not reasons, tuple(reasons))
