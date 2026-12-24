"""Per-purpose inference timeouts (300 s general ceiling, 600 s only for an approved heavy purpose), timeout retry policy
and cooperative cancellation of an in-flight inference (kernel gateway + local adapter)."""
from __future__ import annotations

import json
import threading

import httpx
import pytest

from aurora.ai_gateway.contracts import (CAP_STRUCTURED, CAP_TEXT, CancelToken, ErrorCategory, GatewayDenied, Message,
                                         ModelDescriptor, ProviderCall, ProviderError, ProviderResult, Usage)
from aurora.ai_gateway.providers.local_adapter import LocalOpenAICompatibleAdapter
from aurora.ai_gateway.purposes import ABSOLUTE_MAX_TIMEOUT, DEFAULT_PURPOSES, PurposeSpec
from test_ai_gateway_pipeline import FakeProvider, build, denied, policy, req

TXT = frozenset({CAP_TEXT})
PURPOSES = {**DEFAULT_PURPOSES,
            "heavy": PurposeSpec(TXT, 1024, max_timeout_seconds=600.0, retry_on_timeout=False)}


def env_heavy(script=None):
    p = FakeProvider(script=script)
    return build([p], pol=policy(allowed_purposes=("planning", "heavy")), purposes=PURPOSES), p


@pytest.mark.parametrize("t,ok", [(30, True), (300, True), (301, True), (600, True), (601, False), (0, False),
                                  (-1, False), (float("nan"), False)])
def test_heavy_purpose_boundaries(t, ok):
    env, p = env_heavy()
    r = req(purpose="heavy", timeout_seconds=t)
    if ok:
        assert env.gw.infer(r).text == "ok"
        assert p.calls[0].timeout_seconds == t                       # exactly the requested value reaches the adapter
    else:
        e = denied(env, r, "request_invalid")
        assert e.reason == "timeout_seconds" and p.calls == []


@pytest.mark.parametrize("t,ok", [(300, True), (300.5, False), (301, False), (600, False)])
def test_general_purpose_stays_capped_at_300(t, ok):
    env, p = env_heavy()
    r = req(purpose="planning", timeout_seconds=t)
    if ok:
        assert env.gw.infer(r).text == "ok"
    else:
        assert denied(env, r, "request_invalid").reason == "timeout_seconds" and p.calls == []


def test_default_registry_has_no_purpose_above_300():
    assert all(s.max_timeout_seconds <= 300.0 for s in DEFAULT_PURPOSES.values())


@pytest.mark.parametrize("v", [0, -5, 601, 10_000, True, "600"])
def test_purpose_spec_rejects_a_ceiling_above_600(v):
    with pytest.raises(ValueError):
        PurposeSpec(TXT, 10, max_timeout_seconds=v)
    assert PurposeSpec(TXT, 10, max_timeout_seconds=ABSOLUTE_MAX_TIMEOUT).max_timeout_seconds == 600.0


def test_timeout_is_final_for_a_heavy_purpose_but_retried_for_the_default():
    env, p = env_heavy([ProviderError(ErrorCategory.TIMEOUT, "slow")] * 5)
    e = denied(env, req(purpose="heavy", timeout_seconds=600), "provider_error")
    assert e.reason == "timeout" and len(p.calls) == 1                 # one attempt only: no repeated 600 s waits
    env2, p2 = env_heavy([ProviderError(ErrorCategory.TIMEOUT, "slow")] * 5)
    denied(env2, req(purpose="planning"), "provider_error")
    assert len(p2.calls) == 3                                          # unchanged bounded retry (MAX_RETRIES=2)


# ------------------------------------------------------------------------------------------------ cancellation
def test_cancelled_before_dispatch_calls_no_provider():
    env, p = env_heavy()
    tok = CancelToken()
    tok.cancel("execution_cancelled")
    e = denied(env, req(purpose="heavy", timeout_seconds=600), "provider_error", cancel=tok)
    assert e.reason == "cancelled" and p.calls == []


def test_cancel_during_the_call_discards_the_late_result_and_does_not_retry_or_fall_back():
    tok = CancelToken()

    def late():
        tok.cancel("execution_cancelled")
        return ProviderResult("LATE RESULT", usage=Usage(1, 1, 2))
    p1 = FakeProvider("ext1", script=[late])
    p2 = FakeProvider("ext2")
    env = build([p1, p2], pol=policy(allowed_purposes=("planning", "heavy")), purposes=PURPOSES)
    e = denied(env, req(purpose="heavy", timeout_seconds=600), "provider_error", cancel=tok)
    assert e.reason == "cancelled" and len(p1.calls) == 1 and p2.calls == []
    assert "LATE RESULT" not in str(e)


def test_cancel_failure_of_the_abandoned_request_is_reported_as_cancelled():
    tok = CancelToken()

    def closed():
        tok.cancel("execution_cancelled")
        return ProviderError(ErrorCategory.UNAVAILABLE, "connection closed")      # what a closed client raises
    env, p = env_heavy([closed])
    assert denied(env, req(purpose="heavy"), "provider_error", cancel=tok).reason == "cancelled"
    assert len(p.calls) == 1


def test_cancel_token_callbacks_fire_once_and_immediately_when_already_cancelled():
    tok, hits = CancelToken(), []
    tok.on_cancel(lambda: hits.append("a"))
    tok.on_cancel(lambda: (_ for _ in ()).throw(RuntimeError("boom")))   # a failing callback never breaks cancel()
    tok.cancel("x")
    tok.cancel("x")
    tok.on_cancel(lambda: hits.append("late"))
    assert hits == ["a", "late"] and tok.cancelled


# ---------------------------------------------------------------------------------------------- local adapter
def _adapter(handler):
    d = ModelDescriptor("local", "qwen-coder", None, "local", frozenset({CAP_TEXT, CAP_STRUCTURED}), None, 4096)
    a = LocalOpenAICompatibleAdapter([d], base_url="http://127.0.0.1:11434/v1")
    clients = []

    def factory():
        c = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False, trust_env=False)
        clients.append(c)
        return c
    a._http_client_factory = factory
    return a, clients


def _call():
    return ProviderCall(request_id="r1", timeout_seconds=600.0, model_id="qwen-coder",
                        messages=(Message("user", "hi"),), max_output_tokens=16)


def _ok():
    return httpx.Response(200, json={"id": "c", "object": "chat.completion", "created": 0, "model": "qwen-coder",
                                     "choices": [{"index": 0, "finish_reason": "stop",
                                                  "message": {"role": "assistant", "content": "x"}}],
                                     "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})


def test_local_adapter_timeout_is_passed_to_the_http_client_and_maps_to_timeout():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)
    a, _ = _adapter(handler)
    with pytest.raises(ProviderError) as e:
        a.generate(_call(), api_key=None, cancel=CancelToken())
    assert e.value.category == ErrorCategory.TIMEOUT


def test_local_adapter_closes_the_client_on_cancel_and_never_returns_a_late_result():
    tok = CancelToken()

    def handler(request):
        tok.cancel("execution_cancelled")             # the user cancels while the model is "computing"
        return _ok()                                   # a late answer arrives anyway
    a, clients = _adapter(handler)
    with pytest.raises(ProviderError) as e:
        a.generate(_call(), api_key=None, cancel=tok)
    assert e.value.category == ErrorCategory.CANCELLED
    assert clients and all(c.is_closed for c in clients)


def test_local_adapter_cancel_from_another_thread_closes_the_in_flight_client():
    tok, started, release = CancelToken(), threading.Event(), threading.Event()
    seen = {}

    def handler(request):
        started.set()
        release.wait(5)
        return _ok()
    a, clients = _adapter(handler)

    def run():
        try:
            a.generate(_call(), api_key=None, cancel=tok)
        except ProviderError as exc:
            seen["cat"] = exc.category
    t = threading.Thread(target=run)
    t.start()
    assert started.wait(5)
    tok.cancel("execution_cancelled")
    assert clients[0].is_closed                       # the in-flight HTTP client was closed by the canceller
    release.set()
    t.join(5)
    assert seen["cat"] == ErrorCategory.CANCELLED
