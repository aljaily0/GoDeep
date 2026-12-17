"""Phase 6: authorization, autonomy/approval gating and offensive-tool guard at the gateway."""
import dataclasses

import pytest

from aurora.agent_contract import EventType
from aurora.soc_assets import AuthorizationDenied
from aurora.soc_policy import OffensiveToolRejected, SocDenied, approval_digest
from aurora.taint import Provenance, user
from aurora.tool_gateway import ToolBlocked, ToolDefinition, ToolGateway
from tests.soc_rig import Rig


def call(r, tool, level="L2", tenant="t1", **args):
    return r.gw.call(r.session(level, tenant), tool, {k: user(v) for k, v in args.items()},
                     selected_by=Provenance.USER)


def obs(r, **over):
    a = {"asset_id": "a1", "authorization_ref": r.auth.authorization_id}
    a.update(over)
    return a


def test_allowed_observe_audited_with_authorization():
    r = Rig()
    assert call(r, "observe_host", "L0", **obs(r)).value == {"events": 3}
    d = r.events(EventType.TOOL_RESULT)[-1].detail
    assert d["authorization_ref"] == r.auth.authorization_id and d["asset_id"] == "a1"
    assert d["action_class"] == "observe"


@pytest.mark.parametrize("args_fn,denial", [
    (lambda r: {"asset_id": "a1"}, "authorization_missing"),
    (lambda r: {"authorization_ref": r.auth.authorization_id}, "asset_missing"),
    (lambda r: obs(r, authorization_ref="auth-nope"), "authorization_unknown"),
    (lambda r: obs(r, asset_id="zzz"), "asset_not_in_scope"),
])
def test_denied_and_audited(args_fn, denial):
    r = Rig()
    with pytest.raises(SocDenied):
        call(r, "observe_host", **args_fn(r))
    assert r.last_denial() == denial
    assert r.tools["observe_host"].calls == []


def test_unregistered_asset_denied_even_if_authorized_scope_lists_it():
    r = Rig()
    r.authority.remove_asset("t1", "a1", "user:ops")
    with pytest.raises(SocDenied):
        call(r, "observe_host", **obs(r))
    assert r.last_denial() == "asset_unknown"


def test_out_of_scope_asset_action_denied():
    r = Rig()
    r.authority.register_asset(__import__("aurora.soc_assets", fromlist=["Asset"]).Asset(
        "a2", "t1", "host", "user:o", "prod"), "user:ops")      # registered but not authorized
    with pytest.raises(SocDenied):
        call(r, "observe_host", **obs(r, asset_id="a2"))
    assert r.last_denial() == "asset_not_in_scope" and r.tools["observe_host"].calls == []


def test_action_class_not_in_scope():
    r = Rig()
    a = r.issue("t1", ["a1"], ["observe"])
    with pytest.raises(SocDenied):
        call(r, "triage_alert", **obs(r, authorization_ref=a.authorization_id))
    assert r.last_denial() == "action_not_in_scope"


def test_expired_not_yet_valid_and_revoked():
    r = Rig()
    a = r.issue("t1", ["a1"], ["observe"], secs=10)
    r.clock.advance(11)
    with pytest.raises(SocDenied):
        call(r, "observe_host", **obs(r, authorization_ref=a.authorization_id))
    assert r.last_denial() == "authorization_expired"
    b = r.issue("t1", ["a1"], ["observe"])
    assert call(r, "observe_host", **obs(r, authorization_ref=b.authorization_id))
    r.authority.revoke(b.authorization_id, "user:ciso", "done")
    with pytest.raises(SocDenied):
        call(r, "observe_host", **obs(r, authorization_ref=b.authorization_id))
    assert r.last_denial() == "authorization_revoked"
    with pytest.raises(AuthorizationDenied) as e:
        r.authority.verify("t1", dataclasses.replace(b).authorization_id, "a1", "observe")
    assert e.value.reason == "authorization_revoked"


def test_not_yet_valid():
    r = Rig()
    a = r.authority.issue("t1", ["a1"], ["observe"], r.clock.now + __import__("datetime").timedelta(hours=1),
                          r.clock.now + __import__("datetime").timedelta(hours=2), "user:ciso", "later")
    with pytest.raises(SocDenied):
        call(r, "observe_host", **obs(r, authorization_ref=a.authorization_id))
    assert r.last_denial() == "authorization_not_yet_valid"


def test_tampered_signature_and_scope():
    r = Rig()
    store = r.authority.store
    store.auths[r.auth.authorization_id] = dataclasses.replace(r.auth, asset_ids=("a1", "b1"))
    with pytest.raises(SocDenied):
        call(r, "observe_host", **obs(r))
    assert r.last_denial() == "signature_invalid"
    store.auths[r.auth.authorization_id] = dataclasses.replace(r.auth, signature="0" * 64)
    with pytest.raises(SocDenied):
        call(r, "observe_host", **obs(r))
    assert r.last_denial() == "signature_invalid"


def test_cross_tenant_asset_and_authorization_denied():
    r = Rig()
    with pytest.raises(SocDenied):                 # t2 session using t1's authorization
        call(r, "observe_host", tenant="t2", **obs(r))
    assert r.last_denial() == "tenant_mismatch"
    b = r.issue("t2", ["b1"], ["observe"])
    with pytest.raises(SocDenied):                 # t2's own auth but t1's asset
        call(r, "observe_host", tenant="t2", **obs(r, authorization_ref=b.authorization_id))
    assert r.last_denial() == "asset_not_in_scope"
    with pytest.raises(ValueError):                # cannot issue for another tenant's asset
        r.issue("t1", ["b1"], ["observe"])


def test_weak_key_and_agent_cannot_issue():
    from aurora.soc_assets import AssetAuthority
    with pytest.raises(ValueError):
        AssetAuthority(b"short")
    r = Rig()
    with pytest.raises(PermissionError):
        r.authority.issue("t1", ["a1"], ["observe"], r.clock.now, r.clock.now, "agent:soc_l2", "x")


def test_l0_l1_cannot_contain_even_with_approval():
    r = Rig()
    ap = r.approvals.grant("t1", approval_digest("t1", "isolate_host", "a1"), "user:carol", 600)
    for lvl in ("L0", "L1"):
        with pytest.raises(SocDenied):
            call(r, "isolate_host", lvl, **obs(r), approval_ref=ap)
        assert r.last_denial() == "autonomy_insufficient"
    assert r.state["isolated"] == set()
    for lvl in ("L0", "L1"):                       # observe/triage still fine
        assert call(r, "triage_alert", lvl, **obs(r))


def test_containment_without_approval_denied_l2_plus():
    r = Rig()
    for lvl in ("L2", "L3", "L4"):
        with pytest.raises(SocDenied):
            call(r, "isolate_host", lvl, **obs(r))
        assert r.last_denial() == "approval_required"
        with pytest.raises(SocDenied):
            call(r, "isolate_host", lvl, **obs(r), approval_ref="appr-forged")
    assert r.state["isolated"] == set()


def test_containment_with_approval_single_use_bound_and_expiring():
    r = Rig()
    ap = r.approvals.grant("t1", approval_digest("t1", "isolate_host", "a1"), "user:carol", 600)
    assert call(r, "isolate_host", **obs(r), approval_ref=ap).value == {"isolated": True}
    assert r.events(EventType.TOOL_RESULT)[-1].detail["approval_ref"] == ap
    with pytest.raises(SocDenied):                 # replay
        call(r, "isolate_host", **obs(r), approval_ref=ap)
    other = r.approvals.grant("t1", approval_digest("t1", "isolate_host", "other"), "user:carol", 600)
    with pytest.raises(SocDenied):                 # bound to a different asset
        call(r, "isolate_host", **obs(r), approval_ref=other)
    old = r.approvals.grant("t1", approval_digest("t1", "isolate_host", "a1"), "user:carol", 5)
    r.clock.advance(6)
    with pytest.raises(SocDenied):
        call(r, "isolate_host", **obs(r), approval_ref=old)
    with pytest.raises(PermissionError):
        r.approvals.grant("t1", "x", "agent:soc_l2", 5)


@pytest.mark.parametrize("name,caps", [
    ("run_exploit", ()), ("helper", ("credential_stuffing",)), ("helper", ("Port-Scan",)),
    ("helper", ("establish persistence",)), ("helper", ("edr_evasion",)),
    ("helper", ("scan_unregistered_targets",)), ("helper", ("lateral movement",)),
])
def test_offensive_tool_registration_rejected(name, caps):
    r = Rig()

    class T:
        def definition(self):
            return ToolDefinition(name=name, capabilities=caps)

        def call(self):
            return 1
    with pytest.raises(OffensiveToolRejected):
        r.gw.register_tool(T(), "user:ops")


def test_soc_tool_registration_requires_security_args_and_known_class():
    r = Rig()

    def mk(**kw):
        class T:
            def definition(self):
                return ToolDefinition(**kw)

            def call(self, **k):
                return 1
        return T()
    with pytest.raises(ValueError):
        r.gw.register_tool(mk(name="x1", action_class="contain",
                              security_relevant_args=("asset_id", "authorization_ref")), "user:ops")
    with pytest.raises(ValueError):
        r.gw.register_tool(mk(name="x2", action_class="exploit"), "user:ops")
    assert r.gw.register_tool(mk(name="x3", capabilities=("read_telemetry",)), "user:ops")


def test_hash_stable_for_non_soc_definitions():
    assert ToolDefinition(name="a").definition_hash() == ToolDefinition(name="a", capabilities=()).definition_hash()
    assert ToolDefinition(name="a").definition_hash() != ToolDefinition(name="a", action_class="observe").definition_hash()
