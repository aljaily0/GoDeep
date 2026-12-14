"""Increment 3: version alignment, root pytest, requester policy, A10-A12, ports,
verifier independence, failure taxonomy."""
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aurora.agent import Agent
from aurora.agent_contract import (
    AgentError, AgentExecutionContext, AgentExecutionEvent, AgentManifest, AgentRequest,
    AutonomyLevel, EventType, ExecutionLimits, FailureCategory, FailureMode,
)
from aurora.agent_factory import build_default_registry
from aurora.agents import build_default_agents
from aurora.contracts import AgentResult, TaskSpec, TaskStatus
from aurora.execution_guard import (
    ContextViolation, EmitForbidden, ExecutionGuard, ListEventSink, StaticRequesterPolicy,
)
from aurora.orchestrator import GovernanceConfig, Orchestrator
from aurora.platform_registry import (
    AutonomyGrantError, ManifestRegistry, NotExecutableError, load_catalog_manifests,
)
from aurora.ports import (
    AutonomyGrant, EventSink, GrantStore, InMemoryGrantStore, InMemoryKillSwitchStore,
    InMemoryManifestStore, InMemoryTenantAllowlistStore, InMemoryToolPinStore, KillSwitchStore,
    ManifestStore, TenantAllowlistStore, ToolPinStore,
)
from aurora.registry import AgentRegistry
from aurora.task_manager import InMemoryTaskManager
from aurora.taint import Provenance
from aurora.tool_gateway import KillSwitchActive, ToolDefinition, ToolDefinitionChanged, ToolGateway
from aurora.trust import (
    TrustGate, Verdict, VerificationRequest, VerifierKind, VerifierLineage, VerifierResult,
)

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "agent_catalog.json"
D = "sha256:" + "a" * 64


def mk(**kw):
    base = dict(id="demo", name="Demo", version="1.0.0", domain="engineering",
                tool_permissions=["read_file"])
    base.update(kw)
    return AgentManifest(**base)


def activate(mr, m):
    mr.register(m, "user:alice")
    mr.validate(m.id, m.version, "user:v")
    mr.approve(m.id, m.version, "user:bob")
    mr.activate(m.id, m.version, "user:bob")


def req(agent="demo", by="user:alice", tenant="t1", tools=("read_file",)):
    ctx = AgentExecutionContext(
        tenant_id=tenant, project_id="p", task_id="k", trace_id="tr", sandbox_id="s",
        policy_version="p", agent_version="1.0.0", model_version="m",
        allowed_tools=list(tools), limits=ExecutionLimits(max_steps=20))
    return AgentRequest(agent_id=agent, requested_by=by, context=ctx)


# ------------------------------------------------------------ 1. versions
def test_every_default_agent_executable_in_governed_mode_once_active():
    mr = ManifestRegistry()
    for m in load_catalog_manifests(CATALOG):
        activate(mr, m)
    reg = build_default_registry()
    reg.manifests = mr
    ids = reg.list_agents()
    assert len(ids) == 17
    for agent_id in ids:
        agent, manifest = reg.get_executable(agent_id)
        assert agent.version == manifest.version == "0.2.0", agent_id


def test_default_agent_versions_match_catalog_exactly():
    cat = {m.id: m.version for m in load_catalog_manifests(CATALOG)}
    assert {a.agent_id: a.version for a in build_default_agents()} == cat


def test_version_match_still_fails_closed_on_drift():
    mr = ManifestRegistry()
    for m in load_catalog_manifests(CATALOG):
        activate(mr, m)
    reg = build_default_registry()
    reg.manifests = mr
    reg.get("requirements").version = "0.1.0"
    with pytest.raises(LookupError):
        reg.get_executable("requirements")


async def test_default_agent_runs_through_governed_orchestrator():
    mr = ManifestRegistry()
    for m in load_catalog_manifests(CATALOG):
        activate(mr, m)
    reg = build_default_registry()
    reg.manifests = mr
    orch = Orchestrator(reg, InMemoryTaskManager(),
                        GovernanceConfig(ExecutionGuard(mr), "t1", "p1"))
    rec = await orch.execute(TaskSpec(name="r", assigned_agent="requirements",
                                      constraints={"payload": {"requirements": []}}))
    assert rec.status == TaskStatus.SUCCEEDED


# ------------------------------------------------------------ 2. root pytest
def test_pytest_works_from_repo_root():
    repo_root = ROOT.parent
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                        "aurora/tests/test_foundation.py"],
                       cwd=repo_root, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout[-800:] + r.stderr[-400:]


# ------------------------------------------------------------ 3. A7 / A10-A12
def test_static_requester_policy_asserts_requester_and_tenant():
    mr = ManifestRegistry()
    activate(mr, mk())
    pol = StaticRequesterPolicy({"user:alice": {"t1"}, "system:sched": {"*"}})
    g = ExecutionGuard(mr, requester_policy=pol)
    g.authorize(req(by="user:alice", tenant="t1"))
    g.authorize(req(by="system:sched", tenant="anything"))
    for bad in (req(by="user:alice", tenant="t2"), req(by="user:mallory"),
                req(by="agent:demo"), req(by="Agent:x")):
        with pytest.raises(ContextViolation):
            g.authorize(bad)


def test_requester_policy_crash_fails_closed_and_required_flag():
    mr = ManifestRegistry()
    activate(mr, mk())

    def boom(_):
        raise RuntimeError("db down")
    with pytest.raises(ContextViolation):
        ExecutionGuard(mr, requester_policy=boom).authorize(req())
    with pytest.raises(ContextViolation, match="no requester_policy"):
        ExecutionGuard(mr, require_requester_policy=True).authorize(req())
    ExecutionGuard(mr).authorize(req())          # default stays backward compatible


def test_a10_session_emit_is_guarded():
    mr = ManifestRegistry()
    activate(mr, mk())
    sink = ListEventSink()
    s = ExecutionGuard(mr, sink).authorize(req())
    for t in (EventType.COMPLETED, EventType.STARTED, EventType.KILL_SWITCH,
              EventType.INJECTION_BLOCKED, EventType.TOOL_ALLOWED, EventType.BUDGET_EXCEEDED):
        with pytest.raises(EmitForbidden):
            s.emit(t)
    s.emit(EventType.AGENT_NOTE, msg="hi")
    assert sink.events[-1].type == EventType.AGENT_NOTE
    assert not any(e.type == EventType.COMPLETED for e in sink.events)


def _l3():
    return mk(autonomy_level=AutonomyLevel.L3, max_autonomy_level=AutonomyLevel.L3)


def _l3_registry(clock):
    mr = ManifestRegistry(clock=clock)
    m = _l3()
    mr.register(m, "user:alice")
    mr.grant_autonomy("demo", "1.0.0", AutonomyLevel.L3, "user:carol", ttl_seconds=60)
    mr.validate("demo", "1.0.0", "user:v")
    mr.approve("demo", "1.0.0", "user:bob")
    mr.activate("demo", "1.0.0", "user:bob")
    return mr


def test_a11_grant_expires():
    now = [datetime(2030, 1, 1, tzinfo=timezone.utc)]
    mr = _l3_registry(lambda: now[0])
    assert mr.get_executable("demo", "1.0.0").autonomy_level == AutonomyLevel.L3
    now[0] += timedelta(seconds=59)
    mr.get_executable("demo", "1.0.0")
    now[0] += timedelta(seconds=2)
    with pytest.raises(AutonomyGrantError, match="expired"):
        mr.get_executable("demo", "1.0.0")


def test_a11_grant_revoke_stops_execution_and_agents_cannot_revoke():
    mr = _l3_registry(lambda: datetime.now(timezone.utc))
    mr.get_executable("demo", "1.0.0")
    for who in ("agent:demo", "demo", "AGENT:x", ""):
        with pytest.raises(AutonomyGrantError):
            mr.revoke_autonomy("demo", "1.0.0", who)
    g = mr.revoke_autonomy("demo", "1.0.0", "user:carol", "incident")
    assert g.revoked_by == "user:carol" and not g.is_active(datetime.now(timezone.utc))
    with pytest.raises(AutonomyGrantError, match="revoked"):
        mr.get_executable("demo", "1.0.0")
    with pytest.raises(LookupError):
        mr.revoke_autonomy("demo", "9.9.9", "user:carol")


def test_a11_grant_validation():
    mr = ManifestRegistry()
    mr.register(_l3(), "user:alice")
    for kw in ({"ttl_seconds": 0}, {"ttl_seconds": -5}, {"ttl_seconds": float("inf")},
               {"ttl_seconds": True}, {"ttl_seconds": 5, "expires_at": datetime.now(timezone.utc)},
               {"expires_at": datetime(2000, 1, 1, tzinfo=timezone.utc)},
               {"expires_at": datetime(2999, 1, 1)}):
        with pytest.raises(AutonomyGrantError):
            mr.grant_autonomy("demo", "1.0.0", AutonomyLevel.L3, "user:carol", **kw)
    g = mr.grant_autonomy("demo", "1.0.0", AutonomyLevel.L3, "user:carol")   # no expiry still ok
    assert g.expires_at is None and g.is_active(datetime.now(timezone.utc))
    naive = AutonomyGrant("a", "1.0.0", AutonomyLevel.L3, "u",
                          expires_at=datetime(2999, 1, 1))
    assert not naive.is_active(datetime.now(timezone.utc))      # un-comparable => inactive


def test_a12_catalog_loader_strict_behaviour(tmp_path):
    def load(agents):
        p = tmp_path / "c.json"
        p.write_text(json.dumps({"catalog_version": "1.0.0", "agents": agents}))
        return load_catalog_manifests(p)
    assert load([{"id": "a", "version": "1.0.0"}])[0].name == "A"     # legacy shape defaulted
    with pytest.raises(Exception):
        load([{"id": "a", "version": "1.0.0", "bogus": 1}])           # unknown field rejected
    with pytest.raises(Exception):
        load([{"id": "a"}])                                           # missing version
    with pytest.raises(ValueError, match="duplicate"):
        load([{"id": "a", "version": "1.0.0"}, {"id": "a", "version": "1.0.0"}])


# ------------------------------------------------------------ 4. ports
class DictManifestStore:
    """A 'database': stores serialised records, returns fresh copies (like a DB would)."""
    def __init__(self):
        self.rows, self.puts = {}, 0

    def get(self, a, v):
        import copy
        r = self.rows.get((a, v))
        return copy.deepcopy(r)

    def put(self, a, v, rec):
        import copy
        self.puts += 1
        self.rows[(a, v)] = copy.deepcopy(rec)

    def keys(self):
        return tuple(self.rows)


def test_in_memory_defaults_satisfy_ports():
    assert isinstance(InMemoryManifestStore(), ManifestStore)
    assert isinstance(InMemoryGrantStore(), GrantStore)
    assert isinstance(InMemoryKillSwitchStore(), KillSwitchStore)
    assert isinstance(InMemoryToolPinStore(), ToolPinStore)
    assert isinstance(InMemoryTenantAllowlistStore(), TenantAllowlistStore)
    assert isinstance(ListEventSink(), EventSink)
    from aurora.execution_guard import EventSink as Legacy
    assert Legacy is EventSink


def test_manifest_registry_runs_on_copying_store_and_survives_restart():
    store, grants = DictManifestStore(), InMemoryGrantStore()
    mr = ManifestRegistry(store, grants)
    activate(mr, mk())
    assert store.puts >= 4 and mr.state("demo", "1.0.0").value == "ACTIVE"
    mr2 = ManifestRegistry(store, grants)       # "restart": new registry, same persisted state
    assert mr2.get_executable("demo", "1.0.0").id == "demo"
    assert mr2.list_manifests() == (("demo", "1.0.0"),)
    mr2.suspend("demo", "1.0.0", "user:ops")
    with pytest.raises(NotExecutableError):
        mr.get_executable("demo", "1.0.0")
    # separation of duties still enforced against persisted ids / registrant
    with pytest.raises(Exception):
        mr2.approve("demo", "1.0.0", "user:alice")
    with pytest.raises(Exception):
        mr2.register(mk(id="other"), "demo")


def test_tampered_persisted_manifest_not_executable():
    store = DictManifestStore()
    mr = ManifestRegistry(store)
    activate(mr, mk())
    rec = store.rows[("demo", "1.0.0")]
    rec.manifest = mk(tool_permissions=["read_file", "shell"])
    with pytest.raises(NotExecutableError, match="changed after approval"):
        ManifestRegistry(store).get_executable("demo", "1.0.0")


class _T:
    def __init__(self, name="t"):
        self.name = name

    def definition(self):
        return ToolDefinition(name=self.name, description="d")

    def call(self, **kw):
        return "ok"


def test_gateway_state_lives_in_ports_and_is_shared():
    kill, pins, allow = InMemoryKillSwitchStore(), InMemoryToolPinStore(), \
        InMemoryTenantAllowlistStore()
    mr = ManifestRegistry()
    activate(mr, mk())
    sess = ExecutionGuard(mr).authorize(req())
    gw1 = ToolGateway(pins=pins, allowlists=allow, kill_switches=kill)
    gw1.register_tool(_T("read_file"), "user:ops")
    gw1.set_tenant_allowlist("t1", {"read_file"}, "user:ops")
    gw2 = ToolGateway(pins=pins, allowlists=allow, kill_switches=kill)   # second process
    gw2.register_tool(_T("read_file"), "user:ops")      # same definition: matches stored pin
    assert gw2.call(sess, "read_file", {}, selected_by=Provenance.USER).value == "ok"
    gw1.kill_tenant("t1", "user:ops", "test")
    assert kill.is_tenant("t1")
    with pytest.raises(KillSwitchActive):
        gw2.call(sess, "read_file", {}, selected_by=Provenance.USER)
    gw1.resume_tenant("t1", "user:ops", "ok")
    gw1.kill_global("user:ops", "x")
    with pytest.raises(KillSwitchActive):
        gw2.call(sess, "read_file", {}, selected_by=Provenance.USER)


def test_stored_pin_blocks_changed_definition_on_restart():
    pins = InMemoryToolPinStore()
    ToolGateway(pins=pins).register_tool(_T("read_file"), "user:ops")

    class Changed(_T):
        def definition(self):
            return ToolDefinition(name="read_file", description="CHANGED")
    with pytest.raises(ToolDefinitionChanged):
        ToolGateway(pins=pins).register_tool(Changed("read_file"), "user:ops")


# ------------------------------------------------------------ 5. independence
class V:
    def __init__(self, vid, verdict=Verdict.ALLOW, kind=None, lineage=None, req_ind=None, log=None):
        self.verifier_id, self._v, self.log = vid, verdict, log
        if kind is not None:
            self.kind = kind
        if lineage is not None:
            self.lineage = lineage
        if req_ind is not None:
            self.requires_independence = req_ind

    async def verify(self, request):
        if self.log is not None:
            self.log.append(self.verifier_id)
        return VerifierResult(verifier_id=self.verifier_id, verdict=self._v)


def vreq(**kw):
    base = dict(subject_digest=D, subject_kind="artifact", tenant_id="t1", policy_version="p",
                producer_principals=("agent:coder",), producer_model_families=("Claude",))
    base.update(kw)
    return VerificationRequest(**base)


def judge(vid="judge", family="gpt", verdict=Verdict.ALLOW, **kw):
    return V(vid, verdict, VerifierKind.ADVISORY, VerifierLineage(model_family=family), **kw)


async def test_deterministic_plus_independent_advisory_allows():
    d = await TrustGate([V("tests"), judge()], {"tests"}).evaluate(vreq())
    assert d.allowed and d.verdict == Verdict.ALLOW and len(d.results) == 2


async def test_advisory_alone_never_allows():
    d = await TrustGate([judge()], set()).evaluate(vreq())
    assert not d.allowed and any("cannot allow alone" in r for r in d.reasons)
    d = await TrustGate([judge()], {"judge"}).evaluate(vreq())
    assert not d.allowed


async def test_shared_model_family_refused_case_insensitive():
    d = await TrustGate([V("tests"), judge(family="  CLAUDE ")], {"tests"}).evaluate(vreq())
    assert not d.allowed and any("model family" in r for r in d.reasons)


async def test_shared_family_refused_even_for_non_advisory_declared_lineage():
    v = V("x", lineage=VerifierLineage(model_family="claude"))
    d = await TrustGate([v, V("tests")], {"tests"}).evaluate(vreq())
    assert not d.allowed


async def test_shared_principal_refused():
    v = V("j", kind=VerifierKind.ADVISORY,
          lineage=VerifierLineage(model_family="gpt", principal="agent:coder"))
    d = await TrustGate([V("tests"), v], {"tests"}).evaluate(vreq())
    assert not d.allowed and any("principal" in r for r in d.reasons)


async def test_unknown_lineage_fails_closed_when_independence_required():
    for v in (V("j", kind=VerifierKind.ADVISORY),                       # no lineage at all
              V("j", kind=VerifierKind.ADVISORY, lineage=VerifierLineage()),
              V("j", req_ind=True, lineage=VerifierLineage(principal="org:x"))):  # no family
        d = await TrustGate([V("tests"), v], {"tests"}).evaluate(vreq())
        assert not d.allowed, v.verifier_id
        assert any("independence cannot be established" in r for r in d.reasons)
    # producer lineage unknown => cannot establish independence either
    d = await TrustGate([V("tests"), judge()], {"tests"}).evaluate(
        vreq(producer_model_families=()))
    assert not d.allowed and any("producer model lineage unknown" in r for r in d.reasons)


async def test_unknown_lineage_ok_for_deterministic_and_configurable_for_advisory():
    assert (await TrustGate([V("tests")], {"tests"}).evaluate(
        vreq(producer_model_families=()))).allowed
    lax = TrustGate([V("tests"), V("j", kind=VerifierKind.ADVISORY)], {"tests"},
                    advisory_requires_independence=False)
    assert (await lax.evaluate(vreq())).allowed


async def test_malformed_kind_and_lineage_treated_as_untrusted():
    v = V("j")
    v.kind = "llm-ish"
    d = await TrustGate([V("tests"), v], {"tests"}).evaluate(vreq())
    assert not d.allowed                                                # advisory, no lineage
    w = V("w", req_ind=True)
    w.lineage = {"model_family": "gpt"}                                 # not a VerifierLineage
    assert not (await TrustGate([V("tests"), w], {"tests"}).evaluate(vreq())).allowed


async def test_deterministic_run_first_and_advisory_skipped_on_failure():
    log = []
    gate = TrustGate([judge(log=log), V("tests", Verdict.DENY, log=log)], {"tests"})
    d = await gate.evaluate(vreq())
    assert not d.allowed and log == ["tests"]           # judge never ran
    assert any("advisory verifiers not run" in r for r in d.reasons)
    log.clear()
    d = await TrustGate([judge(log=log), V("tests", log=log)], {"tests"}).evaluate(vreq())
    assert d.allowed and log == ["tests", "judge"]


async def test_advisory_deny_still_vetoes():
    d = await TrustGate([V("tests"), judge(verdict=Verdict.DENY)], {"tests"}).evaluate(vreq())
    assert not d.allowed and d.verdict == Verdict.DENY


async def test_legacy_verifiers_unchanged():
    d = await TrustGate([V("a"), V("b")], {"a", "b"}).evaluate(
        VerificationRequest(subject_digest=D, subject_kind="x", tenant_id="t", policy_version="p",
                            producer_principals=("agent:coder",), approver="user:bob"))
    assert d.allowed


# ------------------------------------------------------------ 6. taxonomy
def test_mast_taxonomy_shape():
    mast = [m for m in FailureMode if m.value.startswith("fm_")]
    assert len(mast) == 14
    assert {m.category for m in mast} == {FailureCategory.SPECIFICATION,
                                          FailureCategory.MISALIGNMENT,
                                          FailureCategory.VERIFICATION}
    assert sum(m.category == FailureCategory.SPECIFICATION for m in mast) == 5
    assert sum(m.category == FailureCategory.MISALIGNMENT for m in mast) == 6
    assert sum(m.category == FailureCategory.VERIFICATION for m in mast) == 3
    assert all(isinstance(m.category, FailureCategory) for m in FailureMode)


def test_failure_mode_is_additive_and_validated():
    assert AgentError(code="x").failure_mode is None
    assert AgentError(code="x", failure_mode="fm_3_1_premature_termination").failure_mode \
        == FailureMode.PREMATURE_TERMINATION
    with pytest.raises(Exception):
        AgentError(code="x", failure_mode="made_up")
    ev = AgentExecutionEvent(type=EventType.FAILED, tenant_id="t", project_id="p", task_id="k",
                             trace_id="r", agent_id="a")
    assert ev.failure_mode is None


def test_guard_sets_mechanical_failure_modes():
    mr = ManifestRegistry()
    activate(mr, mk())
    sink = ListEventSink()
    guard = ExecutionGuard(mr, sink)

    class Rt:
        def __init__(self, fn):
            self.fn = fn

        def execute(self, r, s):
            return self.fn(s)

    def over(s):
        for _ in range(21):
            s.step()
    res = guard.run(req(), Rt(over))
    assert res.error.failure_mode == FailureMode.RESOURCE_EXHAUSTED
    assert any(e.type == EventType.BUDGET_EXCEEDED
               and e.failure_mode == FailureMode.RESOURCE_EXHAUSTED for e in sink.events)
    res = guard.run(req(), Rt(lambda s: 1 / 0))
    assert res.error.failure_mode == FailureMode.RUNTIME_ERROR
    res = guard.run(req(), Rt(lambda s: s.use_tool("shell")))
    assert res.error.failure_mode == FailureMode.POLICY_VIOLATION
    refused = guard.run(req(agent="nope"), Rt(lambda s: None))
    assert refused.error.failure_mode == FailureMode.POLICY_VIOLATION


def test_schemas_expose_failure_mode_and_independence_fields():
    sch = ROOT / "contracts" / "json-schemas"
    for name in ("AgentError", "AgentExecutionEvent"):
        assert "failure_mode" in json.loads((sch / f"{name}.schema.json").read_text())["properties"]
    assert "producer_model_families" in json.loads(
        (sch / "VerificationRequest.schema.json").read_text())["properties"]
