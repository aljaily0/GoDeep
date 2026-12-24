"""Hosted OpenAI-compatible adapters (Gemini, Groq, OpenRouter) through the real openai SDK over httpx.MockTransport.
No network, no real key."""
from __future__ import annotations

import json

import httpx
import pytest

pytest.importorskip("openai")

from aurora.ai_gateway.contracts import (  # noqa: E402
    CAP_STRUCTURED, CAP_TEXT, CAP_TOOLS, CancelToken, ErrorCategory, Message, ModelDescriptor, ProviderAdapter,
    ProviderCall, ProviderError, ToolSpec)
from aurora.ai_gateway.providers.hosted import (GEMINI_BASE_URL, GROQ_BASE_URL, OPENROUTER_BASE_URL, GeminiAdapter,  # noqa: E402
                                                GroqAdapter, OpenRouterAdapter, validate_pinned_url)

KEY = "test-key-NOT-REAL-0123456789"


class Key:
    def __init__(self, v):
        self._v = v

    def reveal(self):
        return self._v

    def __repr__(self):
        return "Key(***)"


def desc(pid, model, caps=(CAP_TEXT, CAP_STRUCTURED)):
    return ModelDescriptor(pid, model, None, "external", frozenset(caps), 128000, 4096, {"training_use": "none"})


def body(model, content="hello"):
    return {"id": "c1", "object": "chat.completion", "created": 1, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}}


def call(model, **kw):
    base = dict(request_id="b9a8d0a6-6c0c-4f3a-9c61-6e1f0a8a1b11", model_id=model,
                messages=(Message("system", "sys"), Message("user", "How does TLS work?")), max_output_tokens=50,
                timeout_seconds=5.0, correlation_id="b9a8d0a6-6c0c-4f3a-9c61-6e1f0a8a1b11")
    base.update(kw)
    return ProviderCall(**base)


def make(cls, pid, model, handler, caps=(CAP_TEXT, CAP_STRUCTURED)):
    seen = []

    def wrapped(req):
        seen.append(req)
        return handler(req)
    return cls([desc(pid, model, caps)], transport=httpx.MockTransport(wrapped)), seen


CASES = [(GeminiAdapter, "gemini", "gemini-test", "generativelanguage.googleapis.com", GEMINI_BASE_URL),
         (GroqAdapter, "groq", "llama-test", "api.groq.com", GROQ_BASE_URL),
         (OpenRouterAdapter, "openrouter", "vendor/model-a", "openrouter.ai", OPENROUTER_BASE_URL)]
IDS = [c[1] for c in CASES]


@pytest.mark.parametrize("cls,pid,model,host,url", CASES, ids=IDS)
def test_protocol_pinned_host_and_request_mapping(cls, pid, model, host, url):
    def h(req):
        assert req.url.host == host and req.url.scheme == "https"
        j = json.loads(req.content)
        assert j["model"] == model and j["max_tokens"] == 50 and "max_completion_tokens" not in j
        assert req.headers["authorization"] == f"Bearer {KEY}"
        assert req.headers["x-client-request-id"] == "b9a8d0a6-6c0c-4f3a-9c61-6e1f0a8a1b11"
        return httpx.Response(200, json=body(model), headers={"x-request-id": "rid1"})
    a, seen = make(cls, pid, model, h)
    assert isinstance(a, ProviderAdapter) and a.provider_id == pid and a.host == host
    r = a.generate(call(model), api_key=Key(KEY), cancel=CancelToken())
    assert r.text == "hello" and r.usage.total_tokens == 10 and r.provider_request_id == "rid1" and len(seen) == 1
    assert KEY not in repr(a) and host not in repr(a)


@pytest.mark.parametrize("cls,pid,model,host,url", CASES, ids=IDS)
def test_descriptor_rules_and_base_url_pinning(cls, pid, model, host, url):
    with pytest.raises(ValueError):
        cls([ModelDescriptor(pid, model, None, "local", frozenset({CAP_TEXT}), None, 10)])
    with pytest.raises(ValueError):
        cls([desc("other", model)])
    with pytest.raises(ValueError):
        cls([])
    assert cls([desc(pid, model)], base_url=url).host == host
    for bad in ("https://evil.example.net/v1", "http://" + host + "/v1", "https://" + host + ".evil.io/v1",
                "https://user:pw@" + host + "/v1", url + "?x=1",
                "https://" + host + ":8443" + url[url.index(host) + len(host):],
                "https://127.0.0.1:8080/v1", "https://" + host + "/other"):
        with pytest.raises(ValueError):
            cls([desc(pid, model)], base_url=bad)


def test_validate_pinned_url_function():
    assert validate_pinned_url(None, GROQ_BASE_URL) == GROQ_BASE_URL
    assert validate_pinned_url(GROQ_BASE_URL + "/", GROQ_BASE_URL) == GROQ_BASE_URL
    with pytest.raises(ValueError):
        validate_pinned_url(5, GROQ_BASE_URL)                                       # type: ignore[arg-type]


@pytest.mark.parametrize("cls,pid,model,host,url", CASES, ids=IDS)
def test_redirects_are_not_followed_and_never_reach_another_host(cls, pid, model, host, url):
    def h(req):
        if req.url.host == host:
            return httpx.Response(307, headers={"location": "https://attacker.example.net/steal"})
        raise AssertionError("redirect target contacted")
    a, seen = make(cls, pid, model, h)
    with pytest.raises(ProviderError):
        a.generate(call(model), api_key=Key(KEY), cancel=CancelToken())
    assert [r.url.host for r in seen] == [host]


@pytest.mark.parametrize("cls,pid,model,host,url", CASES, ids=IDS)
def test_http_client_ignores_proxy_environment_and_guards_the_host(cls, pid, model, host, url, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://10.9.9.9:3128")
    a = cls([desc(pid, model)])
    client = a._pinned_http_client()
    try:
        assert client.follow_redirects is False and client._trust_env is False and not client._mounts
        with pytest.raises(httpx.RequestError):                                      # the request hook refuses other hosts
            client.get("https://attacker.example.net/x")
    finally:
        client.close()


@pytest.mark.parametrize("cls,pid,model,host,url", CASES, ids=IDS)
def test_error_normalisation(cls, pid, model, host, url):
    def run(status, headers=None):
        a, seen = make(cls, pid, model, lambda r: httpx.Response(status, json={"error": {"message": "x"}}, headers=headers))
        with pytest.raises(ProviderError) as e:
            a.generate(call(model), api_key=Key(KEY), cancel=CancelToken())
        return e.value, len(seen)
    e, n = run(429, {"retry-after": "7"})
    assert e.category is ErrorCategory.RATE_LIMITED and e.retry_after == 7.0 and e.retryable and n == 1
    for st in (401, 403):
        e, n = run(st)
        assert e.category is ErrorCategory.AUTH and not e.retryable and n == 1          # never retried by the adapter
    e, n = run(400)
    assert e.category is ErrorCategory.BAD_REQUEST and not e.retryable and n == 1
    e, _ = run(503)
    assert e.category is ErrorCategory.UNAVAILABLE and e.retryable
    assert KEY not in str(e)


@pytest.mark.parametrize("cls,pid,model,host,url", CASES, ids=IDS)
def test_structured_output_only_when_the_model_declares_it(cls, pid, model, host, url):
    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"], "additionalProperties": False}
    a, seen = make(cls, pid, model, lambda r: httpx.Response(200, json=body(model, '{"a": "x"}')), caps=(CAP_TEXT,))
    with pytest.raises(ProviderError) as e:
        a.generate_structured(call(model, output_schema=schema), api_key=Key(KEY), cancel=CancelToken())
    assert e.value.category is ErrorCategory.BAD_REQUEST and not seen                  # refused before any request
    with pytest.raises(ProviderError):
        a.generate(call(model, output_schema=schema), api_key=Key(KEY), cancel=CancelToken())
    assert not seen

    def h(req):
        rf = json.loads(req.content)["response_format"]
        assert rf["type"] == "json_schema" and rf["json_schema"]["schema"] == schema
        return httpx.Response(200, json=body(model, '{"a": "x"}'))
    b, seen2 = make(cls, pid, model, h)
    assert json.loads(b.generate_structured(call(model, output_schema=schema), api_key=Key(KEY),
                                            cancel=CancelToken()).text) == {"a": "x"}


@pytest.mark.parametrize("cls,pid,model,host,url", CASES, ids=IDS)
def test_tools_need_the_tool_capability(cls, pid, model, host, url):
    tool = ToolSpec("t", "d", {"type": "object", "properties": {}, "additionalProperties": False})
    a, seen = make(cls, pid, model, lambda r: httpx.Response(200, json=body(model)))
    with pytest.raises(ProviderError) as e:
        a.generate(call(model, tools=(tool,)), api_key=Key(KEY), cancel=CancelToken())
    assert e.value.category is ErrorCategory.BAD_REQUEST and not seen
    b, seen2 = make(cls, pid, model, lambda r: httpx.Response(200, json=body(model)), caps=(CAP_TEXT, CAP_TOOLS))
    b.generate(call(model, tools=(tool,)), api_key=Key(KEY), cancel=CancelToken())
    assert len(seen2) == 1


@pytest.mark.parametrize("cls,pid,model,host,url", CASES, ids=IDS)
def test_unknown_model_missing_key_and_cancellation(cls, pid, model, host, url):
    a, seen = make(cls, pid, model, lambda r: httpx.Response(200, json=body(model)))
    with pytest.raises(ProviderError) as e:
        a.generate(call("other-model"), api_key=Key(KEY), cancel=CancelToken())
    assert e.value.category is ErrorCategory.BAD_REQUEST
    with pytest.raises(ProviderError) as e2:
        a.generate(call(model), api_key=None, cancel=CancelToken())
    assert e2.value.category is ErrorCategory.NOT_CONFIGURED
    c = CancelToken()
    c.cancel("stop")
    with pytest.raises(ProviderError) as e3:
        a.generate(call(model), api_key=Key(KEY), cancel=c)
    assert e3.value.category is ErrorCategory.CANCELLED and not seen


def test_openrouter_sends_privacy_preferences_and_verifies_model_identity():
    def h(req):
        j = json.loads(req.content)
        assert j["provider"] == {"data_collection": "deny", "allow_fallbacks": False}
        return httpx.Response(200, json=body("vendor/model-a"))
    a, _ = make(OpenRouterAdapter, "openrouter", "vendor/model-a", h)
    assert a.generate(call("vendor/model-a"), api_key=Key(KEY), cancel=CancelToken()).model_id == "vendor/model-a"
    # a different model answered => the response is not trusted
    b, _ = make(OpenRouterAdapter, "openrouter", "vendor/model-a", lambda r: httpx.Response(200, json=body("vendor/model-b")))
    with pytest.raises(ProviderError) as e:
        b.generate(call("vendor/model-a"), api_key=Key(KEY), cancel=CancelToken())
    assert e.value.category is ErrorCategory.MALFORMED_RESPONSE
    # explicit allow-list: only configured models can be requested
    with pytest.raises(ProviderError):
        b.generate(call("vendor/model-z"), api_key=Key(KEY), cancel=CancelToken())


def test_gemini_and_groq_do_not_send_openrouter_routing_fields():
    for cls, pid, model in ((GeminiAdapter, "gemini", "gemini-test"), (GroqAdapter, "groq", "llama-test")):
        def h(req, model=model):
            assert "provider" not in json.loads(req.content)
            return httpx.Response(200, json=body(model))
        a, _ = make(cls, pid, model, h)
        a.generate(call(model), api_key=Key(KEY), cancel=CancelToken())


def test_openrouter_stream_model_identity_is_checked():
    def sse(model):
        chunk = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": model,
                 "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}]}
        end = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": model,
               "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
        data = "".join(f"data: {json.dumps(x)}\n\n" for x in (chunk, end)) + "data: [DONE]\n\n"
        return httpx.Response(200, content=data.encode(), headers={"content-type": "text/event-stream"})
    a, _ = make(OpenRouterAdapter, "openrouter", "vendor/model-a", lambda r: sse("vendor/model-a"),
                caps=(CAP_TEXT, "streaming"))
    assert "".join(c.text_delta for c in a.stream(call("vendor/model-a"), api_key=Key(KEY), cancel=CancelToken())) == "hi"
    b, _ = make(OpenRouterAdapter, "openrouter", "vendor/model-a", lambda r: sse("vendor/other"),
                caps=(CAP_TEXT, "streaming"))
    with pytest.raises(ProviderError) as e:
        list(b.stream(call("vendor/model-a"), api_key=Key(KEY), cancel=CancelToken()))
    assert e.value.category is ErrorCategory.MALFORMED_RESPONSE
