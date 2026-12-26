"""Provider health states, circuit breaker (unit + integrated into routing/dispatch) and the model approval hook."""
from __future__ import annotations

import pytest

from aurora.ai_gateway.contracts import ErrorCategory, GatewayDenied, Pricing, ProviderError, ProviderResult, Usage
from aurora.ai_gateway.health import ProviderHealthRegistry, ProviderState
from test_ai_gateway_pipeline import FakeProvider, build, egress, ext, ncalls, pk_policy, pk_req, policy, req


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def reg(threshold=3, open_s=30.0):
    c = Clock()
    return ProviderHealthRegistry(failure_threshold=threshold, open_seconds=open_s, clock=c), c


# ------------------------------------------------------------------------------------------------ breaker unit
def test_breaker_state_machine_closed_open_half_open_closed():
    r, c = reg()
    assert r.state("p").state is ProviderState.AVAILABLE and r.would_allow("p") and r.acquire("p")
    r.record_failure("p", ErrorCategory.UNAVAILABLE)
    assert r.state("p").state is ProviderState.DEGRADED and r.would_allow("p")
    r.record_failure("p", ErrorCategory.TIMEOUT)
    r.record_failure("p", ErrorCategory.UNKNOWN)                                    # threshold reached: OPEN
    st = r.state("p")
    assert st.state is ProviderState.UNAVAILABLE and st.consecutive_failures == 3 and st.retry_at == 1030.0
    assert not r.would_allow("p") and not r.acquire("p")
    c.t = 1029.9
    assert not r.acquire("p")
    c.t = 1030.0                                                                    # open interval elapsed: HALF-OPEN
    assert r.would_allow("p")
    assert r.acquire("p") and not r.acquire("p") and not r.would_allow("p")         # exactly one probe in flight
    r.record_failure("p", ErrorCategory.UNAVAILABLE)                                # probe fails: OPEN again
    assert r.state("p").state is ProviderState.UNAVAILABLE and not r.acquire("p")
    c.t = 1060.0
    assert r.acquire("p")
    r.record_success("p")                                                           # probe succeeds: CLOSED
    assert r.state("p").state is ProviderState.AVAILABLE and r.acquire("p") and r.acquire("p")


def test_success_resets_consecutive_failures():
    r, _ = reg()
    for _ in range(2):
        r.record_failure("p", ErrorCategory.UNAVAILABLE)
    r.record_success("p")
    for _ in range(2):
        r.record_failure("p", ErrorCategory.UNAVAILABLE)
    assert r.would_allow("p") and r.state("p").state is ProviderState.DEGRADED


def test_rate_limit_auth_bad_request_and_operator_states():
    r, c = reg()
    r.record_failure("p", ErrorCategory.RATE_LIMITED, retry_after=12)
    assert r.state("p").state is ProviderState.RATE_LIMITED and not r.would_allow("p")
    c.t += 12
    assert r.would_allow("p") and r.state("p").state is ProviderState.AVAILABLE
    for _ in range(10):
        r.record_failure("p", ErrorCategory.BAD_REQUEST)                            # says nothing about health
        r.record_failure("p", ErrorCategory.CONTENT_FILTER)
    assert r.state("p").state is ProviderState.AVAILABLE
    r.record_failure("q", ErrorCategory.AUTH)                                       # rejected credential
    assert r.state("q").state is ProviderState.CONFIGURATION_ERROR and not r.would_allow("q")
    r.record_failure("n", ErrorCategory.NOT_CONFIGURED)
    assert r.state("n").state is ProviderState.CONFIGURATION_ERROR
    c.t += 31
    assert r.acquire("q")                                                           # re-probed after the interval
    r.record_success("q")
    assert r.state("q").state is ProviderState.AVAILABLE
    r.disable("p")
    assert r.state("p").state is ProviderState.DISABLED and not r.would_allow("p") and not r.acquire("p")
    r.enable("p")
    assert r.would_allow("p")
    assert set(r.snapshot()) == {"p", "q", "n"}


def test_release_probe_frees_the_half_open_slot_and_config_is_validated():
    r, c = reg(threshold=1)
    r.record_failure("p", ErrorCategory.UNAVAILABLE)
    c.t += 31
    assert r.acquire("p") and not r.acquire("p")
    r.release_probe("p")
    assert r.acquire("p")
    with pytest.raises(ValueError):
        ProviderHealthRegistry(failure_threshold=0)


# ------------------------------------------------------------------------------------------------ integrated
def test_open_breaker_skips_the_provider_and_falls_back():
    registry, clock = reg(threshold=1, open_s=30)
    p1 = ext("ext1", pricing=Pricing("USD", 1, 1), script=[ProviderError(ErrorCategory.UNAVAILABLE, "x")] * 10)
    p2 = ext("ext2", pricing=Pricing("USD", 2, 2))
    env = build([p1, p2], pol=pk_policy(), egress_firewall=egress(), health=registry)
    assert env.gw.infer(pk_req()).provenance["provider"] == "ext2"                  # ext1 fails once, breaker opens
    n1 = len(p1.calls)
    assert env.gw.provider_health()["ext1"].state is ProviderState.UNAVAILABLE
    assert env.gw.provider_health()["ext2"].state is ProviderState.AVAILABLE
    res = env.gw.infer(pk_req())                                                    # ext1 is not even attempted
    assert res.provenance["provider"] == "ext2" and len(p1.calls) == n1
    assert any("provider_circuit_open" in r for r in env.audit.records[-1].routing_reasons)
    clock.t += 31                                                                   # half-open probe goes to ext1
    p1.script = [ProviderResult("ok", usage=Usage(1, 1, 2))]
    assert env.gw.infer(pk_req()).provenance["provider"] == "ext1"
    assert env.gw.provider_health()["ext1"].state is ProviderState.AVAILABLE


def test_open_breaker_on_the_only_provider_denies_without_a_call():
    registry, _ = reg(threshold=1)
    p = FakeProvider("loc", "local", script=[ProviderError(ErrorCategory.UNAVAILABLE, "x")] * 10)
    env = build([p], pol=None, health=registry)
    with pytest.raises(GatewayDenied):
        env.gw.infer(req())
    n = len(p.calls)
    with pytest.raises(GatewayDenied) as e:
        env.gw.infer(req())
    assert e.value.code == "no_authorized_provider" and len(p.calls) == n


def test_auth_and_bad_request_are_never_retried_and_auth_marks_configuration_error():
    p = ext("ext1", script=[ProviderError(ErrorCategory.AUTH, "x")] * 5)
    env = build([p], pol=pk_policy(), egress_firewall=egress())
    with pytest.raises(GatewayDenied):
        env.gw.infer(pk_req())
    assert len(p.calls) == 1 and env.gw.provider_health()["ext1"].state is ProviderState.CONFIGURATION_ERROR
    q = FakeProvider("loc", "local", script=[ProviderError(ErrorCategory.BAD_REQUEST, "x")] * 5)
    env2 = build([q])
    with pytest.raises(GatewayDenied):
        env2.gw.infer(req())
    assert len(q.calls) == 1 and env2.gw.provider_health()["loc"].state is ProviderState.AVAILABLE


def test_rate_limit_marks_the_provider_and_retries_stay_bounded():
    p = ext("ext1", script=[ProviderError(ErrorCategory.RATE_LIMITED, "x", retry_after=5)] * 10)
    env = build([p], pol=pk_policy(), egress_firewall=egress())
    with pytest.raises(GatewayDenied):
        env.gw.infer(pk_req())
    assert len(p.calls) == 3 and env.gw.provider_health()["ext1"].state is ProviderState.RATE_LIMITED


def test_operator_disable_blocks_dispatch():
    env = build([ext()], pol=pk_policy(), egress_firewall=egress())
    env.gw.health_registry.disable("ext1")
    with pytest.raises(GatewayDenied):
        env.gw.infer(pk_req())
    assert ncalls(env) == 0 and env.gw.provider_health()["ext1"].state is ProviderState.DISABLED


# ------------------------------------------------------------------------------------------------ model approval hook
def test_unapproved_models_are_never_routed():
    approved = {("ext1", "m1")}
    env = build([FakeProvider("ext1"), FakeProvider("ext2")], pol=policy(), model_approved=lambda p, m: (p, m) in approved)
    assert env.gw.infer(req()).provenance["provider"] == "ext1"
    approved.clear()
    with pytest.raises(GatewayDenied) as e:
        env.gw.infer(req())
    assert e.value.code == "no_authorized_provider" and any("model_not_approved" in r
                                                           for r in env.audit.records[-1].routing_reasons)
    assert len(env.providers["ext1"].calls) == 1 and not env.providers["ext2"].calls


def test_model_approval_failure_is_fail_closed_and_default_is_backward_compatible():
    def boom(p, m):
        raise RuntimeError("registry down")
    env = build([FakeProvider("ext1")], pol=policy(), model_approved=boom)
    with pytest.raises(GatewayDenied):
        env.gw.infer(req())
    assert ncalls(env) == 0
    env2 = build([FakeProvider("ext1")], pol=policy())                              # not supplied: all models approved
    assert env2.gw.infer(req()).provenance["provider"] == "ext1"


def test_unapproved_external_model_is_not_used_for_public_knowledge_either():
    env = build([ext()], pol=pk_policy(), egress_firewall=egress(), model_approved=lambda p, m: False)
    with pytest.raises(GatewayDenied):
        env.gw.infer(pk_req())
    assert ncalls(env) == 0
