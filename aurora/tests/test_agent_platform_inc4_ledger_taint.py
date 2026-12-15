"""Increment 4 (ledger + taint hardening): persistent single-use decisions, taint laundering."""
import dataclasses
import json
import os
import threading
from datetime import timedelta

import pytest

from aurora.agent_contract import AgentManifest, AgentRequest, AgentExecutionContext, ExecutionLimits
from aurora.contracts import utc_now
from aurora.ports import DecisionLedger, DecisionLedgerStore, InMemoryDecisionLedger
from aurora.release import ReleaseController
from aurora.taint import (
    Allowance, DECLASSIFY_TOOL, Provenance, TaintError, TaintPolicy, Tainted, declassify,
    declassify_allowance, declassification_log, derive, is_trusted, matches_laundered,
    set_declassification_hook, system, untrusted, unwrap, user, _clear_laundered,
)
from aurora.trust import ConsumeResult, TrustGate, Verdict, VerificationRequest, VerifierResult

D = "sha256:" + "a" * 64
KEY = b"k" * 32


class OkV:
    verifier_id = "tests"

    async def verify(self, r):
        return VerifierResult(verifier_id="tests", verdict=Verdict.ALLOW)


class Clock:
    def __init__(self):
        self.now = utc_now()

    def __call__(self):
        return self.now


def vreq():
    return VerificationRequest(subject_digest=D, subject_kind="artifact", tenant_id="t1",
                               policy_version="pv1", producer_principals=("agent:c",))


class SharedStore:
    """Stand-in for a DB table: several ledger "instances" (processes) share one dict."""

    def __init__(self, clock):
        self.rows = {}
        self.clock = clock

    def view(self):
        return _View(self)


class _View:
    def __init__(self, store):
        self.s = store

    def consume(self, decision_id, expires_at=None):
        if expires_at is not None and self.s.clock() >= expires_at:
            return False
        if decision_id in self.s.rows:
            return False
        self.s.rows[decision_id] = expires_at
        return True

    def prune(self, now=None):
        now = now or self.s.clock()
        dead = [k for k, v in self.s.rows.items() if v is not None and now >= v]
        for k in dead:
            del self.s.rows[k]
        return len(dead)


@pytest.fixture(autouse=True)
def _fresh():
    _clear_laundered()
    set_declassification_hook(None)
    yield
    set_declassification_hook(None)
    _clear_laundered()


# ======================================================================= ledger
async def test_ports_are_protocols_and_default_is_in_memory():
    assert isinstance(InMemoryDecisionLedger(), DecisionLedgerStore)
    assert DecisionLedger is DecisionLedgerStore


async def test_consume_once_and_replay_across_two_gates_sharing_a_store():
    clk = Clock()
    store = SharedStore(clk)
    g1 = TrustGate([OkV()], {"tests"}, signing_key=KEY, clock=clk)
    g2 = TrustGate([OkV()], {"tests"}, signing_key=KEY, clock=clk)   # "other process", same key
    d = await g1.evaluate(vreq())
    assert g1.consume_decision(d, store.view()) == ConsumeResult.CONSUMED
    assert g2.consume_decision(d, store.view()) == ConsumeResult.REPLAYED
    assert g1.consume_decision(d, store.view()) == ConsumeResult.REPLAYED


async def test_restart_simulation_with_persistent_store():
    clk = Clock()
    store = SharedStore(clk)
    gate = TrustGate([OkV()], {"tests"}, signing_key=KEY, clock=clk)
    d = await gate.evaluate(vreq())
    assert gate.consume_decision(d, store.view()) == ConsumeResult.CONSUMED
    # restart: brand-new gate, brand-new ledger view, same durable rows
    gate2 = TrustGate([OkV()], {"tests"}, signing_key=KEY, clock=clk)
    assert gate2.consume_decision(d, store.view()) == ConsumeResult.REPLAYED
    # contrast: the in-memory default does NOT survive a restart (documented limitation)
    assert gate2.consume_decision(d, InMemoryDecisionLedger(clk)) == ConsumeResult.CONSUMED


async def test_in_memory_default_two_instances_do_not_share():
    clk = Clock()
    gate = TrustGate([OkV()], {"tests"}, clock=clk)
    d = await gate.evaluate(vreq())
    assert gate.consume_decision(d, InMemoryDecisionLedger(clk)) == ConsumeResult.CONSUMED
    assert gate.consume_decision(d, InMemoryDecisionLedger(clk)) == ConsumeResult.CONSUMED


async def test_expiry_cannot_be_consumed_even_after_prune():
    clk = Clock()
    ledger = InMemoryDecisionLedger(clk)
    gate = TrustGate([OkV()], {"tests"}, clock=clk)
    d = await gate.evaluate(vreq())
    clk.now += timedelta(seconds=301)
    assert gate.consume_decision(d, ledger, 300.0) == ConsumeResult.EXPIRED
    assert len(ledger) == 0
    # at the store level too, expiry wins over "not yet present"
    assert ledger.consume("x" * 8, clk.now - timedelta(seconds=1)) is False
    assert ledger.prune() == 0
    # consumed, expired, pruned: still not consumable again
    d2 = await gate.evaluate(vreq())
    assert gate.consume_decision(d2, ledger, 300.0) == ConsumeResult.CONSUMED
    clk.now += timedelta(seconds=301)
    assert ledger.prune() == 1 and len(ledger) == 0
    assert gate.consume_decision(d2, ledger, 300.0) == ConsumeResult.EXPIRED
    assert ledger.consume(d2.decision_id, d2.decided_at + timedelta(seconds=300)) is False


async def test_prune_keeps_live_and_no_expiry_rows_and_bounds_growth():
    clk = Clock()
    ledger = InMemoryDecisionLedger(clk)
    for i in range(50):
        assert ledger.consume(f"id{i}", clk.now + timedelta(seconds=10))
    assert ledger.consume("forever") is True      # None = never expires, never pruned
    assert ledger.consume("later", clk.now + timedelta(seconds=1000))
    clk.now += timedelta(seconds=11)
    assert ledger.prune() == 50
    assert len(ledger) == 2
    assert ledger.consume("later", clk.now + timedelta(seconds=1000)) is False


async def test_store_error_fails_closed():
    clk = Clock()
    gate = TrustGate([OkV()], {"tests"}, clock=clk)
    d = await gate.evaluate(vreq())

    class Boom:
        def consume(self, *a, **k):
            raise RuntimeError("db down")

        def prune(self, now=None):
            raise RuntimeError("db down")

    assert gate.consume_decision(d, Boom()) == ConsumeResult.STORE_ERROR

    class Truthy:                  # malformed answers are not "True"
        def consume(self, *a, **k):
            return 1

    class NoneAns:
        def consume(self, *a, **k):
            return None

    assert gate.consume_decision(d, Truthy()) == ConsumeResult.REPLAYED
    assert gate.consume_decision(d, NoneAns()) == ConsumeResult.REPLAYED


async def test_invalid_decisions_never_reach_store():
    clk = Clock()
    gate = TrustGate([OkV()], {"tests"}, clock=clk)
    other = TrustGate([OkV()], {"tests"}, clock=clk)       # different random key
    calls = []

    class Spy:
        def consume(self, *a, **k):
            calls.append(a)
            return True

    d = await gate.evaluate(vreq())
    assert gate.consume_decision(await other.evaluate(vreq()), Spy()) == ConsumeResult.INVALID
    assert gate.consume_decision(d.model_copy(update={"tenant_id": "t2"}), Spy()) \
        == ConsumeResult.INVALID
    assert gate.consume_decision("nope", Spy()) == ConsumeResult.INVALID
    assert gate.consume_decision(d.model_copy(update={"decision_id": None}), Spy()) \
        == ConsumeResult.INVALID
    assert calls == []


def test_in_memory_rejects_malformed_inputs():
    clk = Clock()
    ledger = InMemoryDecisionLedger(clk)
    assert ledger.consume("") is False
    assert ledger.consume(None) is False                       # type: ignore[arg-type]
    assert ledger.consume("a-id", "tomorrow") is False         # type: ignore[arg-type]
    assert ledger.consume("a-id", clk.now.replace(tzinfo=None)) is False   # naive vs aware


def test_in_memory_is_atomic_under_threads():
    ledger = InMemoryDecisionLedger()
    wins = []

    def go():
        wins.append(ledger.consume("same-id", utc_now() + timedelta(minutes=5)))

    ts = [threading.Thread(target=go) for _ in range(32)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert wins.count(True) == 1


def _ctl(gate, ledger):
    c = ReleaseController(approval_gate=None, require_trust=True, trust_gate=gate,
                          decision_ledger=ledger)
    ok = type("PD", (), {"allowed": True, "reasons": []})()
    c.approval_gate = type("AG", (), {"evaluate": lambda *a, **k: ok})()
    c.deployment_gate = type("DG", (), {"evaluate": lambda *a, **k: ok})()
    return c


def _release(c, d):
    return c.release(D, None, None, action="promote", tenant_id="t1", trust_decision=d,
                     deploy_canary=lambda *a: None,
                     read_metrics=lambda *a: type("M", (), {
                         "sample_count": 10**6, "error_rate": 0.0, "latency_p95_ms": 1.0,
                         "availability": 1.0})(),
                     promote=lambda *a: None, rollback=lambda *a: None)


async def test_release_controller_replay_across_controllers_and_store_failure():
    clk = Clock()
    store = SharedStore(clk)
    gate = TrustGate([OkV()], {"tests"}, signing_key=KEY, clock=clk)
    d = await gate.evaluate(vreq())
    r1 = _release(_ctl(gate, store.view()), d)
    r2 = _release(_ctl(gate, store.view()), d)       # second controller, same store
    assert r1.state.value == "promoted"
    assert r2.state.value == "blocked"
    assert "already used" in " ".join(r2.decision.reasons)

    class Boom:
        def consume(self, *a, **k):
            raise OSError("down")

    d2 = await gate.evaluate(vreq())
    r3 = _release(_ctl(gate, Boom()), d2)
    assert r3.state.value == "blocked"
    assert "fail closed" in " ".join(r3.decision.reasons)
    # the failed attempt consumed nothing: with a working store it can still be used once
    assert _release(_ctl(gate, store.view()), d2).state.value == "promoted"


# ======================================================================= taint
EVIL = "rm -rf / --no-preserve-root"


def test_str_format_bytes_percent_fstring_raise():
    t = untrusted(EVIL)
    for fn in (str, bytes, lambda x: f"{x}", lambda x: "{}".format(x),
               lambda x: "%s" % x, lambda x: format(x, ""), lambda x: "a" + x,
               lambda x: x + "a", lambda x: "".join([x]), lambda x: os.fspath(x),
               lambda x: json.dumps({"k": x}), lambda x: int(x), lambda x: len(x)):
        with pytest.raises(TypeError):
            fn(t)
    with pytest.raises(TaintError):
        str(t)
    with pytest.raises(TaintError):
        f"{t:>10}"
    with pytest.raises(TaintError):
        bytes(t)
    with pytest.raises(TaintError):
        str(user("hello world"))       # trusted values too: the label must not be dropped


def test_repr_is_redacted_and_nested_repr_does_not_leak():
    t = untrusted(EVIL, source="web")
    assert EVIL not in repr(t)
    assert EVIL not in repr({"k": [t]})
    assert "external" in repr(t) and "web" in repr(t)
    assert EVIL not in repr(derive(EVIL, t))


def test_equality_hash_and_dataclass_api_still_work():
    a, b = untrusted("same-value"), untrusted("same-value")
    assert a == b and hash(a) == hash(b) and a != user("same-value")
    assert a != "same-value"
    assert {a: 1}[b] == 1
    assert dataclasses.replace(a, source="x").source == "x"


def test_value_access_of_untrusted_blocks_trusted_relabel_of_same_string():
    t = untrusted(EVIL)
    assert not matches_laundered(EVIL)              # nothing extracted yet
    plain = t.value                                  # public API retained
    assert matches_laundered(plain)
    assert not user(plain).trusted
    assert user(plain).provenance == Provenance.EXTERNAL
    assert not system(plain).trusted
    assert not user({"cmd": [plain]}).trusted
    # normalisation: whitespace / case / NFKC variants of the same string
    assert not user("  RM -RF /   --no-preserve-root ").trusted
    assert not user("ｒｍ -rf / --no-preserve-root").trusted


def test_replace_relabel_and_unwrap_and_declassify_relabel_blocked():
    t = untrusted(EVIL)
    assert not dataclasses.replace(t, provenance=Provenance.USER).trusted
    _clear_laundered()
    assert not user(unwrap(untrusted(EVIL))).trusted
    _clear_laundered()
    al = declassify_allowance("user:alice", "display only")
    out = declassify(untrusted(EVIL), "show in UI", al)
    assert out == EVIL and not user(out).trusted


def test_trusted_label_created_before_extraction_is_caught_at_call_time():
    pre = user(EVIL)                       # labelled before anything was extracted
    assert pre.trusted
    untrusted(EVIL).value                  # now the content is known to be untrusted-derived
    pol = TaintPolicy()
    v = pol.check("send", ("to",), (), Provenance.SYSTEM, {"to": pre}, None)
    assert v
    assert any("security-relevant arg 'to'" in x for x in v)


def test_gateway_policy_rejects_laundered_raw_string_with_explanation():
    t = untrusted("attacker@evil.test")
    raw = t.value
    pol = TaintPolicy()
    v = pol.check("send", ("to",), (), Provenance.SYSTEM, {"to": raw}, None)
    assert v and "matches declassified untrusted content" in v[0]
    v = pol.check("send", ("to",), (), Provenance.SYSTEM, {"to": user(raw)}, None)
    assert v                                              # relabel downgraded
    # an explicit allowance for that exact value still works (audited human decision)
    pol.allow(Allowance("send", "to", "user:alice", "known partner",
                        frozenset({"attacker@evil.test"})))
    assert pol.check("send", ("to",), (), Provenance.SYSTEM, {"to": user(raw)}, None) == []


def test_unwrap_records_untrusted_only_and_declassify_requires_allowance():
    base = len(declassification_log())
    unwrap(user("trusted data here"))
    unwrap(["plain"])
    assert len(declassification_log()) == base
    unwrap(untrusted("some web text"), reason="indexing")
    rec = declassification_log()[-1]
    assert rec.kind == "unwrap" and rec.provenance == "external" and rec.reason == "indexing"
    with pytest.raises(PermissionError):
        declassify(untrusted("x-content"), "why", None)               # type: ignore[arg-type]
    with pytest.raises(PermissionError):
        declassify(untrusted("x-content"), "why",
                   Allowance("send", None, "user:alice", "not a declassify allowance"))
    with pytest.raises(ValueError):
        declassify(untrusted("x-content"), "  ", declassify_allowance("user:alice", "r"))
    with pytest.raises(ValueError):                                   # agents cannot grant
        declassify_allowance("agent:x", "r")
    al = declassify_allowance("user:alice", "render in UI", purpose="ui")
    assert al.tool == DECLASSIFY_TOOL
    assert declassify({"a": [untrusted("hello there")]}, "render", al) == {"a": ["hello there"]}
    last = declassification_log()[-1]
    assert (last.kind, last.granted_by, last.purpose, last.reason) == (
        "declassify", "user:alice", "ui", "render")


def test_failing_audit_hook_denies_declassification():
    def boom(rec):
        raise RuntimeError("audit sink down")
    set_declassification_hook(boom)
    with pytest.raises(RuntimeError):
        declassify(untrusted("secret stuff"), "r", declassify_allowance("user:alice", "r"))
    with pytest.raises(RuntimeError):
        unwrap(untrusted("secret stuff"))


def test_short_strings_are_not_tracked_to_avoid_false_positives():
    untrusted("ok").value
    assert user("ok").trusted               # below the fingerprint threshold (documented)


def test_legit_trusted_values_unaffected_when_nothing_extracted():
    untrusted(EVIL)                         # merely creating a label extracts nothing
    assert user(EVIL).trusted
    assert is_trusted([user("a long enough path"), system(3)])


def test_residual_known_bypasses_are_documented_not_closed():
    t = untrusted(EVIL)
    # raw attribute read bypasses the access hook
    plain = object.__getattribute__(t, "value")
    assert user(plain).trusted
    _clear_laundered()
    # modified strings are not matched
    p2 = t.value
    assert user(p2[:10]).trusted and user(p2.upper() + "!").trusted
    # asdict / vars-style reads
    assert dataclasses.asdict(untrusted("another secret"))["value"] == "another secret"
    # object.__setattr__ relabel
    t2 = untrusted("zzz-value-1")
    object.__setattr__(t2, "provenance", Provenance.USER)
    assert t2.trusted


def test_gateway_flow_end_to_end_with_laundering_attempt():
    from aurora.execution_guard import ExecutionGuard, ListEventSink
    from aurora.platform_registry import ManifestRegistry
    from aurora.tool_gateway import InjectionBlocked, ToolDefinition, ToolGateway

    class Send:
        ran = 0

        def definition(self):
            return ToolDefinition(name="send", security_relevant_args=("to",))

        def call(self, **kw):
            Send.ran += 1
            return "sent"

    mr = ManifestRegistry()
    mr.register(AgentManifest(id="demo", name="Demo", version="1.0.0", domain="e",
                              tool_permissions=["send"]), "user:alice")
    mr.validate("demo", "1.0.0", "user:v")
    mr.approve("demo", "1.0.0", "user:bob")
    mr.activate("demo", "1.0.0", "user:bob")
    sink = ListEventSink()
    gw = ToolGateway(sink)
    gw.register_tool(Send(), "user:admin")
    gw.set_tenant_allowlist("t1", {"send"}, "user:admin")
    ctx = AgentExecutionContext(
        tenant_id="t1", project_id="p", task_id="k", trace_id="tr", sandbox_id="s",
        policy_version="p", agent_version="1.0.0", model_version="m", allowed_tools=["send"],
        limits=ExecutionLimits(cost_budget=1.0))
    s = ExecutionGuard(mr, sink).authorize(
        AgentRequest(agent_id="demo", requested_by="user:alice", context=ctx))
    doc = gw.call(s, "send", {"to": system("ops@corp.test")}, selected_by=Provenance.SYSTEM)
    assert doc.provenance == Provenance.TOOL_OUTPUT
    email = untrusted("attacker@evil.test", Provenance.RETRIEVED)
    for to in (email, user(email.value), user(unwrap(email)), email.value):
        with pytest.raises(InjectionBlocked):
            gw.call(s, "send", {"to": to}, selected_by=Provenance.SYSTEM)
    assert Send.ran == 1


def test_declassify_track_false_is_audited_but_not_fingerprinted():
    al = declassify_allowance("system:pipeline", "orchestrator consumes tool result")
    base = len(declassification_log())
    out = declassify(untrusted("deterministic result"), "consume", al, track=False)
    assert out == "deterministic result"
    assert len(declassification_log()) == base + 1
    assert user(out).trusted                        # explicit trusted-runtime opt-out
