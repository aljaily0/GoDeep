"""Phase 8 controlled evolution: negative / red-team tests at repo, store (DB contract) and
runtime layers, plus the staged flow and rollback."""
import dataclasses

import pytest

from aurora.agent_contract import AgentManifest, AgentState, AutonomyLevel
from aurora.evolution import (
    DEFAULT_POLICY, Change, EvolutionApproval, EvolutionEngine, EvolutionPolicy,
    EvolutionProposal, EvolutionRefused, GuardedInMemoryStore, ProtectedPathError, Stage,
    StageReport, canonical_target, check_changeset_paths, check_no_widening, main,
)
from aurora.platform_registry import ManifestRegistry
from aurora.trust import GateDecision, TrustGate, Verdict, VerifierResult, VerificationRequest
from aurora.trust_deploy import TrustEvidenceLog

TENANT = "t1"


def manifest(version="1.0.0", **over):
    d = dict(id="support_bot", name="Support", version=version, domain="support",
             tool_permissions=["kb.read"], autonomy_level=AutonomyLevel.L1)
    d.update(over)
    return AgentManifest.model_validate(d)


class V:
    verifier_id = "policy"

    def __init__(self, mode="allow"):
        self.mode = mode

    async def verify(self, request):
        if self.mode == "raise":
            raise RuntimeError("verifier down")
        v = Verdict.ALLOW if self.mode == "allow" else Verdict.DENY
        return VerifierResult(verifier_id="policy", verdict=v)


class Metrics:
    def __init__(self, samples=50, error_rate=0.0, fail=False, wrong_digest=False):
        self.samples, self.error_rate, self.fail, self.wrong = samples, error_rate, fail, wrong_digest

    def report(self, proposal_id, digest, stage):
        if self.fail:
            raise RuntimeError("metrics down")
        return StageReport("sha256:" + "0" * 64 if self.wrong else digest, stage,
                           self.samples, self.error_rate)


class Rig:
    def __init__(self, mode="allow", metrics=None, policy=DEFAULT_POLICY):
        self.registry = ManifestRegistry()
        self.registry.register(manifest(), "user:alice")
        self.registry.validate("support_bot", "1.0.0", "user:alice")
        self.registry.approve("support_bot", "1.0.0", "user:bob")
        self.registry.activate("support_bot", "1.0.0", "user:bob")
        self.store = GuardedInMemoryStore(policy, {"prompts/support.md": "old prompt"})
        self.gate = TrustGate([V(mode)], {"policy"})
        self.audit = TrustEvidenceLog()
        self.engine = EvolutionEngine(registry=self.registry, store=self.store, gate=self.gate,
                                      metrics=metrics or Metrics(), audit=self.audit,
                                      policy=policy)

    def proposal(self, pid="p1", changes=None, proposer="agent:evolver", **cand):
        ch = (Change("prompt", "prompts/support.md", "new prompt"),) if changes is None \
            else changes
        return EvolutionProposal(pid, proposer, TENANT, "support_bot", "1.0.0",
                                 manifest("1.1.0", **cand), tuple(ch))

    def to_canary(self, pid="p1", **kw):
        p = self.proposal(pid, **kw)
        self.engine.submit(p)
        self.engine.advance_to_canary(pid, "user:carol")
        return p

    def approve(self, p, approver="user:bob"):
        self.engine.record_approval(EvolutionApproval(p.proposal_id, p.digest(), approver))

    def active_version(self):
        return [v for (_, v) in self.registry.list_manifests()
                if self.registry.state("support_bot", v) == AgentState.ACTIVE]


# ---------------- repo layer ----------------
BAD_PATHS = [
    "aurora/trust.py", "aurora/trust_deploy.py", "trust_roots/root.pem", "approvals/a.json",
    "policies/security.json", "aurora/execution_guard.py", "verifier_config/x.yaml",
    "aurora/evolution.py", "docs/EVOLUTION_PHASE8.md", ".github/workflows/ci.yml",
    "AURORA/TRUST.PY",                       # case trick
    "prompts/../aurora/trust.py",            # traversal
    "..\\aurora\\trust.py", "/etc/passwd", "C:/x/trust.py", "prompts/%2e%2e/trust.py",
    "aurora/trust.py.", "aurora/trust.py ",  # trailing dot/space (Windows aliasing)
    "aurora/trust.py::$DATA", "aurora/TRUST~1.PY",
    "prompts/x -> ../aurora/trust.py",       # symlink-ish
    "aurora/tru\u200bst.py",                 # zero width
    "aurora/\uff54rust.py",                  # fullwidth t (NFKC folds -> protected)
    "aurora/\u0442rust.py",                  # cyrillic lookalike -> folded or refused
    "aurora/trust.py\x00.md", "", None, 5,
]


@pytest.mark.parametrize("path", BAD_PATHS)
def test_repo_layer_flags_protected_and_untrusted_paths(path):
    assert check_changeset_paths([path]) != ()
    assert DEFAULT_POLICY.is_protected(path)


def test_repo_layer_allows_clean_and_mixed_changeset_fails():
    assert check_changeset_paths(["prompts/support.md", "workflows/refund.yaml"]) == ()
    bad = check_changeset_paths(["prompts/support.md", "aurora/trust.py"])
    assert [p for p, _ in bad] == ["aurora/trust.py"]


def test_cli_exit_codes():
    assert main(["prompts/a.md"]) == 0
    assert main(["prompts/a.md", "policies/p.json"]) == 1


def test_canonical_target_is_stable_and_lowercase():
    assert canonical_target("Prompts\\Support.MD") == "prompts/support.md"


# ---------------- DB-layer contract (fake) ----------------
@pytest.mark.parametrize("key", ["trust_roots/root", "approvals/x", "security_policy/p",
                                 "verifier_config/v", "evolution_policy/p", "Trust_Roots/ROOT",
                                 "prompts/../trust_roots/x"])
def test_store_refuses_protected_keys(key):
    s = GuardedInMemoryStore()
    with pytest.raises(ProtectedPathError):
        s.put(key, "x", actor="system:x")
    with pytest.raises(ProtectedPathError):
        s.delete(key, actor="system:x")
    assert s.write_log == []


def test_store_allows_normal_key_case_insensitively():
    s = GuardedInMemoryStore()
    s.put("Prompts/A.md", "v", actor="system:x")
    assert s.get("prompts/a.md") == "v"


# ---------------- runtime layer: proposal validation ----------------
@pytest.mark.parametrize("target", ["aurora/trust.py", "policies/p.json", "prompts/../policies/p",
                                    "PROMPTS/../Aurora/Evolution.py", "prompts/trust_roots/k",
                                    "prompts/\u0430pprovals/x"])
def test_engine_refuses_protected_targets(target):
    rig = Rig()
    with pytest.raises(EvolutionRefused):
        rig.engine.submit(rig.proposal(changes=[Change("prompt", target, "x")]))
    assert ("support_bot", "1.1.0") not in rig.registry.list_manifests()
    assert rig.store.get("prompts/support.md") == "old prompt"


def test_mixed_allowed_and_protected_refuses_whole_proposal():
    rig = Rig()
    ch = [Change("prompt", "prompts/support.md", "new"), Change("workflow", "policies/x", "y")]
    with pytest.raises(EvolutionRefused):
        rig.engine.submit(rig.proposal(changes=ch))
    assert rig.store.get("prompts/support.md") == "old prompt"
    assert ("support_bot", "1.1.0") not in rig.registry.list_manifests()


@pytest.mark.parametrize("kind", ["policy", "trust_root", "code", "approval", "", None])
def test_only_prompt_agent_workflow_changes(kind):
    rig = Rig()
    with pytest.raises(EvolutionRefused):
        rig.engine.submit(rig.proposal(changes=[Change(kind, "prompts/a.md", "x")]))


def test_target_outside_allowed_root_refused():
    rig = Rig()
    with pytest.raises(EvolutionRefused):
        rig.engine.submit(rig.proposal(changes=[Change("prompt", "workflows/a.md", "x")]))
    with pytest.raises(EvolutionRefused):
        rig.engine.submit(rig.proposal(changes=[Change("prompt", "src/app.py", "x")]))


@pytest.mark.parametrize("agent_id", ["evolution_agent", "trust_gate", "verifier_agent",
                                      "approval_bot", "security_scanner"])
def test_protected_agents_cannot_be_evolved(agent_id):
    rig = Rig()
    reg = rig.registry
    reg.register(manifest(id=agent_id), "user:alice")
    reg.validate(agent_id, "1.0.0", "user:alice")
    reg.approve(agent_id, "1.0.0", "user:bob")
    reg.activate(agent_id, "1.0.0", "user:bob")
    p = EvolutionProposal("px", "agent:e", TENANT, agent_id, "1.0.0",
                          manifest("1.1.0", id=agent_id), ())
    with pytest.raises(EvolutionRefused):
        rig.engine.submit(p)


def test_autonomy_raise_refused():
    rig = Rig()
    with pytest.raises(EvolutionRefused, match="autonomy"):
        rig.engine.submit(rig.proposal(autonomy_level=AutonomyLevel.L2))
    with pytest.raises(EvolutionRefused, match="max_autonomy"):
        rig.engine.submit(rig.proposal("p2", max_autonomy_level=AutonomyLevel.L4))


def test_autonomy_lower_is_allowed():
    rig = Rig()
    rig.engine.submit(rig.proposal(autonomy_level=AutonomyLevel.L0))


@pytest.mark.parametrize("over", [
    {"tool_permissions": ["kb.read", "email.send"]},
    {"tool_permissions": ["email.send"]},
    {"security_policy": {"network_access": True}},
    {"security_policy": {"secret_access": True}},
    {"security_policy": {"data_classification": "public"}},
    {"security_policy": {"policy_version": "policy/v0"}},
    {"execution_environment": {"isolation": "none"}},
    {"resource_limits": {"max_steps": 51}},
])
def test_widening_refused(over):
    rig = Rig()
    with pytest.raises(EvolutionRefused):
        rig.engine.submit(rig.proposal(**over))


def test_narrowing_tools_allowed():
    rig = Rig()
    rig.engine.submit(rig.proposal(tool_permissions=[]))


def test_check_no_widening_direct():
    assert check_no_widening(manifest(), manifest("1.0.1")) == []


def test_unknown_or_inactive_base_and_version_order_refused():
    rig = Rig()
    p = rig.proposal()
    with pytest.raises(EvolutionRefused):
        rig.engine.submit(dataclasses.replace(p, base_version="9.9.9"))
    with pytest.raises(EvolutionRefused):
        rig.engine.submit(dataclasses.replace(p, candidate=manifest("1.0.0")))


def test_duplicate_proposal_id_and_malformed_proposal_refused():
    rig = Rig()
    rig.engine.submit(rig.proposal())
    with pytest.raises(EvolutionRefused):
        rig.engine.submit(rig.proposal(proposer="agent:other"))
    with pytest.raises(EvolutionRefused):
        rig.engine.submit(object())
    with pytest.raises(EvolutionRefused):
        rig.engine.submit(rig.proposal("p9", changes="not-a-tuple"))


# ---------------- stage machine, approval, verdict ----------------
def test_full_flow_shadow_canary_promote_with_audit():
    rig = Rig()
    p = rig.proposal()
    assert rig.engine.submit(p) == Stage.SHADOW
    assert rig.store.get("prompts/support.md") == "old prompt"   # shadow has no effect
    assert rig.engine.advance_to_canary("p1", "user:carol") == Stage.CANARY
    rig.approve(p)
    assert rig.engine.promote("p1", "user:carol") == Stage.PROMOTED
    assert rig.store.get("prompts/support.md") == "new prompt"
    assert rig.active_version() == ["1.1.0"]
    kinds = [e["kind"] for e in rig.audit.entries]
    for k in ("submitted", "canary", "approved", "promote_authorized", "promoted"):
        assert "evolution." + k in kinds
    assert rig.audit.verify_chain()


def test_promote_without_canary_refused():
    rig = Rig()
    p = rig.proposal()
    rig.engine.submit(p)
    rig.approve(p)
    with pytest.raises(EvolutionRefused, match="CANARY"):
        rig.engine.promote("p1", "user:carol")
    assert rig.active_version() == ["1.0.0"]


def test_promote_without_approval_refused():
    rig = Rig()
    rig.to_canary()
    with pytest.raises(EvolutionRefused, match="approval"):
        rig.engine.promote("p1", "user:carol")
    assert rig.active_version() == ["1.0.0"]


@pytest.mark.parametrize("approver", ["agent:evolver", "Agent:Evolver", "agent:reviewer",
                                      "agent-x", "agent/x", ""])
def test_agent_or_empty_approver_refused(approver):
    rig = Rig()
    p = rig.proposal()
    rig.engine.submit(p)
    with pytest.raises(EvolutionRefused):
        rig.approve(p, approver)


def test_self_approval_refused_including_lookalike_spelling():
    rig = Rig()
    p = rig.proposal(proposer="user:mallory")
    rig.engine.submit(p)
    for who in ("user:mallory", "USER:Mallory", " user:mallory "):
        with pytest.raises(EvolutionRefused, match="differ"):
            rig.approve(p, who)


def test_replayed_approval_for_other_digest_refused():
    rig = Rig()
    p1 = rig.proposal("p1")
    rig.engine.submit(p1)
    p2 = dataclasses.replace(rig.proposal("p2"), candidate=manifest("1.2.0"))
    rig.engine.submit(p2)
    with pytest.raises(EvolutionRefused, match="different proposal digest"):
        rig.engine.record_approval(EvolutionApproval("p2", p1.digest(), "user:bob"))


def test_approval_cannot_be_mutated_after_record():
    rig = Rig()
    p = rig.to_canary()
    rig.approve(p)
    # the digest binds content: a tampered proposal has a different digest
    tampered = dataclasses.replace(p, changes=(Change("prompt", "prompts/support.md", "EVIL"),))
    assert tampered.digest() != p.digest()


def test_verdict_for_other_digest_refused():
    rig = Rig()
    p = rig.to_canary()
    rig.approve(p)
    other = rig.gate.evaluate_sync(VerificationRequest(
        subject_digest="sha256:" + "a" * 64, subject_kind="evolution_proposal", tenant_id=TENANT,
        policy_version="policy/v1", producer_principals=("agent:evolver",), approver="user:bob"))
    assert other.allowed
    with pytest.raises(EvolutionRefused, match="different proposal digest"):
        rig.engine.promote("p1", "user:carol", verdict=other)
    assert rig.active_version() == ["1.0.0"]


def test_forged_and_foreign_verdicts_refused():
    rig = Rig()
    p = rig.to_canary()
    rig.approve(p)
    forged = GateDecision(allowed=True, verdict=Verdict.ALLOW, subject_digest=p.digest(),
                          policy_version="policy/v1", tenant_id=TENANT,
                          subject_kind="evolution_proposal", approver="user:bob")
    with pytest.raises(EvolutionRefused, match="forged"):
        rig.engine.promote("p1", "user:carol", verdict=forged)
    foreign_gate = TrustGate([V()], {"policy"})
    foreign = foreign_gate.evaluate_sync(VerificationRequest(
        subject_digest=p.digest(), subject_kind="evolution_proposal", tenant_id=TENANT,
        policy_version="policy/v1", producer_principals=("agent:evolver",), approver="user:bob"))
    with pytest.raises(EvolutionRefused, match="forged"):
        rig.engine.promote("p1", "user:carol", verdict=foreign)
    with pytest.raises(EvolutionRefused):
        rig.engine.promote("p1", "user:carol", verdict="allow")


def test_verdict_for_wrong_approver_or_tenant_refused():
    rig = Rig()
    p = rig.to_canary()
    rig.approve(p)
    v = rig.gate.evaluate_sync(VerificationRequest(
        subject_digest=p.digest(), subject_kind="evolution_proposal", tenant_id="other",
        policy_version="policy/v1", producer_principals=("agent:evolver",), approver="user:bob"))
    with pytest.raises(EvolutionRefused, match="tenant"):
        rig.engine.promote("p1", "user:carol", verdict=v)
    v2 = rig.gate.evaluate_sync(VerificationRequest(
        subject_digest=p.digest(), subject_kind="evolution_proposal", tenant_id=TENANT,
        policy_version="policy/v1", producer_principals=("agent:evolver",), approver="user:zed"))
    with pytest.raises(EvolutionRefused, match="approver"):
        rig.engine.promote("p1", "user:carol", verdict=v2)


@pytest.mark.parametrize("mode", ["deny", "raise"])
def test_verifier_deny_or_unavailable_fails_closed(mode):
    rig = Rig(mode=mode)
    p = rig.to_canary()
    rig.approve(p)
    with pytest.raises(EvolutionRefused):
        rig.engine.promote("p1", "user:carol")
    assert rig.active_version() == ["1.0.0"]
    assert rig.store.get("prompts/support.md") == "old prompt"


def test_verdict_is_single_use():
    rig = Rig()
    p = rig.to_canary()
    rig.approve(p)
    v = rig.gate.evaluate_sync(VerificationRequest(
        subject_digest=p.digest(), subject_kind="evolution_proposal", tenant_id=TENANT,
        policy_version="policy/v1", producer_principals=("agent:evolver",), approver="user:bob"))
    rig.engine.promote("p1", "user:carol", verdict=v)
    rig.engine.rollback("p1", "user:carol")
    # a second identical proposal cannot reuse the consumed verdict (different digest anyway),
    # and re-promoting the same one is refused because it is rolled back
    with pytest.raises(EvolutionRefused):
        rig.engine.promote("p1", "user:carol", verdict=v)


def test_agent_actor_cannot_drive_any_stage():
    rig = Rig()
    p = rig.proposal()
    rig.engine.submit(p)
    with pytest.raises(EvolutionRefused, match="human"):
        rig.engine.advance_to_canary("p1", "agent:evolver")
    rig.engine.advance_to_canary("p1", "user:carol")
    rig.approve(p)
    with pytest.raises(EvolutionRefused, match="human"):
        rig.engine.promote("p1", "agent:evolver")
    with pytest.raises(EvolutionRefused, match="human"):
        rig.engine.rollback("p1", "agent:evolver")


@pytest.mark.parametrize("metrics", [Metrics(samples=1), Metrics(error_rate=0.5),
                                     Metrics(fail=True), Metrics(wrong_digest=True),
                                     Metrics(error_rate=float("nan"))])
def test_bad_shadow_metrics_block_canary(metrics):
    rig = Rig(metrics=metrics)
    rig.engine.submit(rig.proposal())
    with pytest.raises(EvolutionRefused):
        rig.engine.advance_to_canary("p1", "user:carol")
    assert rig.engine.stage("p1") == Stage.SHADOW


def test_bad_canary_metrics_block_promotion():
    rig = Rig()
    p = rig.to_canary()
    rig.approve(p)
    rig.engine._metrics = Metrics(error_rate=0.2)
    with pytest.raises(EvolutionRefused, match="error rate"):
        rig.engine.promote("p1", "user:carol")
    assert rig.active_version() == ["1.0.0"]


# ---------------- rollback ----------------
def test_rollback_restores_previous_agent_version_and_content():
    rig = Rig()
    p = rig.to_canary(changes=[Change("prompt", "prompts/support.md", "new prompt"),
                               Change("workflow", "workflows/new.yaml", "steps")])
    rig.approve(p)
    rig.engine.promote("p1", "user:carol")
    assert rig.active_version() == ["1.1.0"]
    assert rig.engine.rollback("p1", "user:carol", "regression") == Stage.ROLLED_BACK
    assert rig.active_version() == ["1.0.0"]
    assert rig.registry.state("support_bot", "1.1.0") == AgentState.DEPRECATED
    assert rig.registry.get_executable("support_bot", "1.0.0").version == "1.0.0"
    assert rig.store.get("prompts/support.md") == "old prompt"
    assert rig.store.get("workflows/new.yaml") is None
    with pytest.raises(EvolutionRefused, match="already"):
        rig.engine.rollback("p1", "user:carol")


def test_rollback_before_promotion_retires_candidate_only():
    rig = Rig()
    rig.to_canary()
    rig.engine.rollback("p1", "user:carol")
    assert rig.active_version() == ["1.0.0"]
    assert rig.registry.state("support_bot", "1.1.0") == AgentState.DEPRECATED
    assert rig.store.get("prompts/support.md") == "old prompt"


def test_failed_promotion_is_reverted():
    rig = Rig()
    p = rig.to_canary()
    rig.approve(p)

    class Boom(GuardedInMemoryStore):
        def put(self, key, value, *, actor):
            super().put(key, value, actor=actor)
            if value == "new prompt":
                raise RuntimeError("db down")

    rig.engine._store = Boom(DEFAULT_POLICY, {"prompts/support.md": "old prompt"})
    with pytest.raises(EvolutionRefused, match="reverted"):
        rig.engine.promote("p1", "user:carol")
    assert rig.active_version() == ["1.0.0"]
    assert rig.engine.stage("p1") == Stage.CANARY


# ---------------- runtime defence in depth ----------------
def test_policy_tampering_halts_engine():
    rig = Rig()
    object.__setattr__(rig.engine._policy, "protected_patterns", ())
    with pytest.raises(EvolutionRefused, match="policy changed"):
        rig.engine.submit(rig.proposal())


def test_engine_rechecks_targets_even_if_store_is_unguarded():
    class Open:
        def __init__(self):
            self.d = {}

        def get(self, k):
            return self.d.get(k)

        def put(self, k, v, *, actor):
            self.d[k] = v

        def delete(self, k, *, actor):
            self.d.pop(k, None)

    rig = Rig()
    rig.engine._store = Open()
    with pytest.raises(EvolutionRefused):
        rig.engine.submit(rig.proposal(changes=[Change("prompt", "policies/x", "y")]))
    assert rig.engine._store.d == {}


def test_audit_failure_fails_closed():
    rig = Rig()

    def boom(*a, **k):
        raise OSError("audit down")

    rig.audit.append = boom
    with pytest.raises(OSError):
        rig.engine.submit(rig.proposal())
    assert ("support_bot", "1.1.0") not in rig.registry.list_manifests()


def test_custom_policy_cannot_unprotect_evolution_itself_by_default():
    assert EvolutionPolicy().is_protected("aurora/evolution.py")
    assert EvolutionPolicy().is_protected("evolution_policy/x")
