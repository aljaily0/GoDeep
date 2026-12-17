import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from aurora.contracts import VerificationEvidence, VerificationStatus
from aurora.execution import HumanApproval, HumanApprovalGate
from aurora.release import CanaryMetrics, ReleaseController, ReleaseState
from aurora.trust_deploy import (
    AttestationChecker, AttestationPolicy, BreakGlassGrant, DeployRequest, DeploymentPipeline,
    DrillPolicy, HmacTestSigner, InMemoryDeployTarget, InMemorySecretStore, Provenance,
    RestoreDrillEvidence, RestoreEvidenceRecorder, Sbom, SecretStoreError, TrustEvidenceLog,
    VerificationOutcome, make_attestation, sha256_digest, sign_policy_bundle,
    verify_policy_bundle,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
SIGNER = HmacTestSigner({"k1": b"test-key-1"})
POLICY = AttestationPolicy(frozenset({"builder:ci"}), frozenset({"refs/heads/main"}))
SBOM_BYTES = b'{"components":[]}'


def digest(c="a"):
    return "sha256:" + c * 64


def att(d=None, **over):
    d = d or digest()
    prov = Provenance("builder:ci", "refs/heads/main", "c0ffee", d)
    sbom = Sbom(d, SBOM_BYTES, sha256_digest(SBOM_BYTES))
    prov = over.get("prov", prov)
    sbom = over.get("sbom", sbom)
    return make_attestation(SIGNER, "k1", d, prov, sbom)


def pipe(verifier=None, target=None, **kw):
    return DeploymentPipeline(
        verifier=verifier or AttestationChecker(SIGNER, POLICY),
        target=target or InMemoryDeployTarget(), clock=lambda: NOW, **kw)


_UNSET = object()


def req(stage, a=_UNSET, d=None, **kw):
    d = d or digest()
    kw.setdefault("author", "user:alice")
    kw.setdefault("approver", "user:bob")
    return DeployRequest(stage, d, att(d) if a is _UNSET else a, **kw)


def promote_all(p, d=None):
    d = d or digest()
    for s in ("staging", "canary", "prod"):
        assert p.deploy(req(s, d=d)).allowed


# --- verification -----------------------------------------------------------------
def test_valid_artifact_passes_all_stages_in_order():
    t = InMemoryDeployTarget()
    p = pipe(target=t)
    promote_all(p)
    assert t.current == {"staging": digest(), "canary": digest(), "prod": digest()}


@pytest.mark.parametrize("stage", ["staging", "canary", "prod"])
def test_unsigned_artifact_denied_at_every_stage(stage):
    t = InMemoryDeployTarget()
    p = pipe(target=t)
    res = p.deploy(req(stage, a=None))
    unsigned = replace(att(), signature="")
    res2 = p.deploy(req(stage, a=unsigned))
    assert not res.allowed and not res2.allowed
    assert any("unsigned" in r for r in res.reasons + res2.reasons)
    assert t.calls == []


def test_tampered_artifact_rejected():
    p = pipe()
    a = att()
    other = digest("b")
    # attestation for a different digest presented for this artifact
    assert not p.deploy(req("staging", a=att(other))).allowed
    # signature over a different provenance (tampered builder claim)
    forged = replace(a, provenance=replace(a.provenance, builder_id="builder:evil"))
    r = p.deploy(req("staging", a=forged))
    assert not r.allowed and any("signature" in x for x in r.reasons)
    # signature does not verify when the artifact_digest is rewritten
    swapped = replace(a, artifact_digest=other)
    assert not p.deploy(req("staging", d=other, a=swapped)).allowed


def test_provenance_and_sbom_checks():
    c = AttestationChecker(SIGNER, POLICY)
    d = digest()
    bad_builder = att(prov=Provenance("builder:evil", "refs/heads/main", "x", d))
    assert any("builder" in r for r in c.verify(bad_builder, d).reasons)
    bad_ref = att(prov=Provenance("builder:ci", "refs/heads/feature", "x", d))
    assert any("source ref" in r for r in c.verify(bad_ref, d).reasons)
    bad_subject = att(prov=Provenance("builder:ci", "refs/heads/main", "x", digest("c")))
    assert any("provenance subject" in r for r in c.verify(bad_subject, d).reasons)
    no_sbom = make_attestation(SIGNER, "k1", d, att().provenance, None)
    assert any("SBOM is missing" in r for r in c.verify(no_sbom, d).reasons)
    bad_sbom = make_attestation(SIGNER, "k1", d, att().provenance,
                                Sbom(d, b"changed", sha256_digest(SBOM_BYTES)))
    assert any("SBOM content" in r for r in c.verify(bad_sbom, d).reasons)
    assert c.verify(att(), "not-a-digest").ok is False


def test_revoked_key_rejected():
    s = HmacTestSigner({"k1": b"test-key-1"}, revoked=frozenset({"k1"}))
    assert not AttestationChecker(s, POLICY).verify(att(), digest()).ok


# --- fail closed -------------------------------------------------------------------
class Down:
    def verify(self, a, d):
        raise ConnectionError("verifier outage")


class Hang:
    def verify(self, a, d):
        time.sleep(2)
        return VerificationOutcome(True)


class Garbage:
    def verify(self, a, d):
        return True


@pytest.mark.parametrize("v,word", [(Down(), "unavailable"), (Garbage(), "invalid")])
def test_verifier_failure_denies_deploy(v, word):
    t = InMemoryDeployTarget()
    r = pipe(verifier=v, target=t).deploy(req("staging"))
    assert not r.allowed and any(word in x for x in r.reasons) and t.calls == []


def test_verifier_timeout_denies():
    t = InMemoryDeployTarget()
    r = pipe(verifier=Hang(), target=t, verifier_timeout_seconds=0.05).deploy(req("staging"))
    assert not r.allowed and any("timed out" in x for x in r.reasons) and t.calls == []


def test_break_glass_cannot_skip_verification_when_verifier_down():
    g = BreakGlassGrant("g1", "user:carol", "production incident INC-1", NOW - timedelta(minutes=1),
                        NOW + timedelta(minutes=30), frozenset({"prod"}))
    p = pipe(verifier=Down())
    r = p.deploy(req("prod", approver=None, break_glass=g))
    assert not r.allowed and r.break_glass_used
    # unsigned artifact with a valid grant is also denied, and the grant is not consumed
    p2 = pipe()
    assert not p2.deploy(req("prod", a=None, approver=None, break_glass=g)).allowed
    assert p2.deploy(req("prod", approver=None, break_glass=g)).allowed


# --- separation of duties ------------------------------------------------------------
@pytest.mark.parametrize("approver", ["user:alice", "User:Alice", " user:alice", None,
                                      "agent:release-bot"])
def test_sod_enforced(approver):
    t = InMemoryDeployTarget()
    r = pipe(target=t).deploy(req("staging", approver=approver))
    assert not r.allowed and t.calls == []


def test_agent_author_denied():
    assert not pipe().deploy(req("staging", author="agent:coder")).allowed


# --- stage order -----------------------------------------------------------------------
def test_stage_order_enforced():
    p = pipe()
    assert not p.deploy(req("canary")).allowed
    assert not p.deploy(req("prod")).allowed
    assert p.deploy(req("staging")).allowed
    assert not p.deploy(req("prod")).allowed       # canary skipped
    assert p.deploy(req("canary")).allowed and p.deploy(req("prod")).allowed
    p2 = pipe()
    p2.deploy(req("staging", d=digest("b")))
    assert not p2.deploy(req("canary")).allowed    # different digest in staging


# --- break-glass ---------------------------------------------------------------------
def grant(**kw):
    base = dict(grant_id="g1", granted_by="user:carol", reason="sev1 outage, INC-42",
                issued_at=NOW - timedelta(minutes=5), expires_at=NOW + timedelta(minutes=30),
                stages=frozenset({"prod"}))
    base.update(kw)
    return BreakGlassGrant(**base)


def test_break_glass_audited_single_use_and_waives_only_approval_and_order():
    t = InMemoryDeployTarget()
    p = pipe(target=t)
    r = p.deploy(req("prod", approver=None, break_glass=grant()))
    assert r.allowed and r.break_glass_used and t.current["prod"] == digest()
    used = [e for e in p.log.entries if e["kind"] == "break_glass_used"]
    assert len(used) == 1 and used[0]["payload"]["reason"] == "sev1 outage, INC-42"
    assert used[0]["payload"]["granted_by"] == "user:carol"
    again = p.deploy(req("prod", approver=None, break_glass=grant()))
    assert not again.allowed and any("already used" in x for x in again.reasons)
    assert p.log.verify_chain()


@pytest.mark.parametrize("kw,word", [
    (dict(expires_at=NOW - timedelta(seconds=1)), "not currently valid"),
    (dict(issued_at=NOW - timedelta(hours=3), expires_at=NOW + timedelta(hours=3)), "maximum"),
    (dict(reason="x"), "reason"),
    (dict(granted_by="user:alice"), "author"),
    (dict(granted_by="agent:bot"), "agent"),
    (dict(stages=frozenset({"staging"})), "stage"),
])
def test_break_glass_invalid_grants_denied_and_audited(kw, word):
    p = pipe()
    r = p.deploy(req("prod", approver=None, break_glass=grant(**kw)))
    assert not r.allowed and any(word in x for x in r.reasons)
    denied = [e for e in p.log.entries if e["kind"] == "deploy_denied"]
    assert denied and denied[-1]["payload"]["break_glass"] is True


def test_break_glass_naive_times_denied():
    g = grant(issued_at=datetime(2026, 1, 1, 11, 0), expires_at=datetime(2026, 1, 1, 13, 0))
    assert not pipe().deploy(req("prod", approver=None, break_glass=g)).allowed


# --- rollback ---------------------------------------------------------------------------
def test_rollback_drill_to_previous_verified_release():
    t = InMemoryDeployTarget()
    p = pipe(target=t)
    d1, d2 = digest("a"), digest("b")
    for d in (d1, d2):
        assert p.deploy(req("staging", d=d)).allowed
    assert t.current["staging"] == d2
    r = p.rollback("staging", "user:oncall")
    assert r.allowed and r.artifact_digest == d1 and t.current["staging"] == d1
    assert p.current("staging") == d1
    assert [e["kind"] for e in p.log.entries][-1] == "rollback_completed"
    assert not p.rollback("staging", "user:oncall").allowed      # nothing earlier
    assert not p.rollback("staging", "agent:bot").allowed


def test_rollback_denied_if_previous_release_fails_reverification():
    t = InMemoryDeployTarget()
    s = HmacTestSigner({"k1": b"test-key-1"})
    p = pipe(verifier=AttestationChecker(s, POLICY), target=t)
    for d in (digest("a"), digest("b")):
        assert p.deploy(req("staging", d=d)).allowed
    s.revoked.add("k1")                                          # key revoked after deploy
    r = p.rollback("staging", "user:oncall")
    assert not r.allowed and t.current["staging"] == digest("b")
    pdown = pipe(verifier=Down(), target=InMemoryDeployTarget())
    pdown.history["staging"] = p.history["staging"]
    assert not pdown.rollback("staging", "user:oncall").allowed


def test_target_failure_denies_and_records_nothing():
    t = InMemoryDeployTarget()
    t.fail_on_deploy = True
    p = pipe(target=t)
    r = p.deploy(req("staging"))
    assert not r.allowed and p.current("staging") is None


# --- policy bundle ---------------------------------------------------------------------
def test_policy_bundle_signature():
    b = sign_policy_bundle(SIGNER, "k1", "v1", b"package x")
    assert verify_policy_bundle(b, SIGNER).ok
    assert not verify_policy_bundle(replace(b, content=b"package evil"), SIGNER).ok
    assert not verify_policy_bundle(replace(b, signature=""), SIGNER).ok
    assert not verify_policy_bundle(None, SIGNER).ok


def test_deploy_denied_with_tampered_policy_bundle():
    b = sign_policy_bundle(SIGNER, "k1", "v1", b"package x")
    bad = replace(b, content=b"package evil")
    assert pipe(policy_bundle=b, policy_signatures=SIGNER).deploy(req("staging")).allowed
    assert not pipe(policy_bundle=bad, policy_signatures=SIGNER).deploy(req("staging")).allowed
    assert not pipe(policy_bundle=b).deploy(req("staging")).allowed   # no verifier => deny


# --- ReleaseController integration -------------------------------------------------------
def _controller():
    return ReleaseController(
        approval_gate=HumanApprovalGate(lambda payload, signature: signature == "trusted"))


def _ev_approval(d):
    ev = VerificationEvidence(
        artifact_digest=d, status=VerificationStatus.PASSED,
        checks={k: True for k in ("static_analysis", "tests", "dependency_scan", "security_scan",
                                  "architecture_policy", "artifact_integrity")},
        verifier_id="external-tvcp", signature_verified=True)
    now = datetime.now(timezone.utc)
    ap = HumanApproval(artifact_digest=d, action="deploy:prod", approver="release-manager",
                       approved_at=now - timedelta(minutes=1),
                       expires_at=now + timedelta(minutes=10), signature="trusted")
    return ev, ap


def test_release_controller_path_promotes_through_gate_and_rolls_back_bad_canary():
    d = digest()
    t = InMemoryDeployTarget()
    p = pipe(target=t)
    assert p.deploy(req("staging")).allowed
    ev, ap = _ev_approval(d)
    ok = p.release_via_controller(_controller(), req("canary"), ev, ap, action="deploy:prod",
                                  read_metrics=lambda x: CanaryMetrics(200, 0.001, 100, 0.9999))
    assert ok.state == ReleaseState.PROMOTED and t.current["prod"] == d
    # unhealthy canary: rolled back, prod untouched
    d2 = digest("b")
    t2 = InMemoryDeployTarget()
    p2 = pipe(target=t2)
    p2.deploy(req("staging", d=d2))
    ev2, ap2 = _ev_approval(d2)
    bad = p2.release_via_controller(_controller(), req("canary", d=d2), ev2, ap2,
                                    action="deploy:prod",
                                    read_metrics=lambda x: CanaryMetrics(200, 0.5, 100, 0.5))
    assert bad.state == ReleaseState.ROLLED_BACK and "prod" not in t2.current
    assert t2.current["canary"] is None


def test_release_controller_path_blocks_unsigned_without_touching_target():
    d = digest()
    t = InMemoryDeployTarget()
    p = pipe(target=t)
    p.deploy(req("staging"))
    t.calls.clear()
    ev, ap = _ev_approval(d)
    r = p.release_via_controller(_controller(), replace(req("canary"), attestation=None), ev, ap,
                                 action="deploy:prod",
                                 read_metrics=lambda x: CanaryMetrics(200, 0, 1, 1))
    assert r.state == ReleaseState.BLOCKED and t.calls == []
    r2 = pipe(verifier=Down(), target=t).release_via_controller(
        _controller(), req("canary"), ev, ap, action="deploy:prod",
        read_metrics=lambda x: CanaryMetrics(200, 0, 1, 1))
    assert r2.state == ReleaseState.BLOCKED and t.calls == []


# --- secrets ---------------------------------------------------------------------------
def test_secret_store_acl_and_no_leak_into_logs():
    store = InMemorySecretStore({"kv/deploy/token": "s3cr3t-value"},
                                {"service:deployer": ("kv/deploy/",)})
    v = store.get("kv/deploy/token", principal="service:deployer")
    assert v.reveal() == "s3cr3t-value"
    assert "s3cr3t-value" not in repr(v) and "s3cr3t-value" not in str(v)
    with pytest.raises(SecretStoreError):
        store.get("kv/deploy/token", principal="user:alice")
    with pytest.raises(SecretStoreError):
        store.get("kv/other", principal="service:deployer")
    log = TrustEvidenceLog()
    log.append("secret_used", {"path": "kv/deploy/token", "value": v})
    assert "s3cr3t-value" not in str(log.entries) and "s3cr3t-value" not in str(store.access_log)


# --- DR evidence -----------------------------------------------------------------------
def drill(**kw):
    base = dict(
        drill_id="d1", kind="pitr", source_instance="pg-primary", restored_instance="pg-drill",
        backup_id="bk-1", target_time=NOW - timedelta(hours=2),
        recovered_to_time=NOW - timedelta(hours=2) + timedelta(seconds=30),
        started_at=NOW - timedelta(hours=1), finished_at=NOW - timedelta(minutes=30),
        source_checksums={"users": "abc", "orders": "def"},
        restored_checksums={"users": "abc", "orders": "def"},
        performed_by="user:dave", reviewed_by="user:erin")
    base.update(kw)
    return RestoreDrillEvidence(**base)


def test_restore_evidence_accepted_and_chained():
    log = TrustEvidenceLog()
    rec = RestoreEvidenceRecorder(log)
    assert rec.record(drill()).ok
    assert log.entries[-1]["kind"] == "dr_restore_drill" and log.entries[-1]["payload"]["accepted"]
    dup = rec.record(drill())
    assert not dup.ok and "already recorded" in dup.reasons[0]
    assert rec.record(drill(drill_id="d2")).ok
    assert len(log.entries) == 3 and log.verify_chain()
    log.entries[0]["payload"]["accepted"] = False        # tamper
    assert not log.verify_chain()


@pytest.mark.parametrize("kw,word", [
    (dict(restored_checksums={"users": "abc", "orders": "BAD"}), "checksums"),
    (dict(restored_checksums={}, source_checksums={}), "integrity checks"),
    (dict(backup_id=""), "backup_id"),
    (dict(reviewed_by="user:dave"), "separation"),
    (dict(restored_instance="pg-primary"), "differ"),
    (dict(finished_at=NOW + timedelta(hours=5)), "RTO"),
    (dict(recovered_to_time=NOW - timedelta(hours=1, minutes=30)), "RPO"),
    (dict(kind="snapshot"), "kind"),
])
def test_incomplete_or_bad_evidence_rejected_and_recorded(kw, word):
    log = TrustEvidenceLog()
    out = RestoreEvidenceRecorder(log, policy=DrillPolicy()).record(drill(**kw))
    assert not out.ok and any(word in r for r in out.reasons)
    assert log.entries[-1]["payload"]["accepted"] is False


def test_evidence_chain_links_deploy_and_drill_events():
    p = pipe()
    p.deploy(req("staging"))
    RestoreEvidenceRecorder(p.log, p.ledger).record(drill())
    assert [e["kind"] for e in p.log.entries] == ["deploy_allowed", "dr_restore_drill"]
    assert p.log.entries[1]["previous_hash"] == p.log.entries[0]["entry_hash"]
    assert p.log.verify_chain()
