"""OpenAIAdapter tests through the real openai SDK over httpx.MockTransport. No network, no real key."""
from __future__ import annotations

import json
import logging

import httpx
import pytest

pytest.importorskip("openai")

from aurora.ai_gateway.contracts import (  # noqa: E402
    CancelToken, ErrorCategory, Message, ModelDescriptor, Pricing, ProviderAdapter, ProviderCall, ProviderError,
    ToolSpec, CAP_STRUCTURED, CAP_TEXT, CAP_TOOLS, CAP_STREAMING,
)
from aurora.ai_gateway.providers.openai_adapter import OpenAIAdapter  # noqa: E402

KEY = "sk-test-SECRETKEY-1234567890"
PROMPT = "TOP-SECRET-PROMPT-TEXT"


class Key:
    def __init__(self, v: str) -> None:
        self._v = v

    def reveal(self) -> str:
        return self._v

    def __repr__(self) -> str:
        return "Key(***)"


def desc() -> ModelDescriptor:
    return ModelDescriptor("openai", "gpt-test", "v1", "external",
                           frozenset({CAP_TEXT, CAP_STRUCTURED, CAP_TOOLS, CAP_STREAMING}), 128000, 4096,
                           {"retention": "30d", "training_use": "none"}, Pricing("USD", 1.0, 2.0, 0.5))


def make(handler):
    seen: list[httpx.Request] = []

    def wrapped(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return handler(req)

    adapter = OpenAIAdapter([desc()], http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(wrapped)))
    return adapter, seen


def call(**kw) -> ProviderCall:
    base = dict(request_id="req-1", model_id="gpt-test", messages=(Message("user", PROMPT),),
                max_output_tokens=100, timeout_seconds=5.0, correlation_id="corr-123")
    base.update(kw)
    return ProviderCall(**base)


def completion(content="hello", finish="stop", tool_calls=None, refusal=None, usage=True, model="gpt-test-2025"):
    msg = {"role": "assistant", "content": content, "refusal": refusal}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    body = {"id": "c1", "object": "chat.completion", "created": 1, "model": model,
            "choices": [{"index": 0, "message": msg, "finish_reason": finish}]}
    if usage:
        body["usage"] = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
                         "prompt_tokens_details": {"cached_tokens": 4}}
    return body


def ok(body, headers=None):
    return httpx.Response(200, json=body, headers={"x-request-id": "req_abc", **(headers or {})})


def test_protocol_and_metadata():
    a = OpenAIAdapter([desc()])
    assert isinstance(a, ProviderAdapter)
    d = a.get_model_capabilities("gpt-test")
    assert d.location == "external" and d.data_handling["retention"] == "30d"
    with pytest.raises(ProviderError) as e:
        a.get_model_capabilities("nope")
    assert e.value.category is ErrorCategory.BAD_REQUEST
    with pytest.raises(ValueError):
        OpenAIAdapter([])
    h = a.health_check()
    assert h.available and KEY not in h.detail


def test_text_request_maps_everything():
    def h(req):
        body = json.loads(req.content)
        assert body["model"] == "gpt-test" and body["max_completion_tokens"] == 100
        assert "stream" not in body
        return ok(completion())
    a, seen = make(h)
    r = a.generate(call(), api_key=Key(KEY), cancel=CancelToken())
    assert r.text == "hello" and r.finish_reason == "stop"
    assert r.provider_request_id == "req_abc" and r.model_id == "gpt-test-2025"
    assert (r.usage.input_tokens, r.usage.output_tokens, r.usage.total_tokens, r.usage.cached_input_tokens) == (10, 5, 15, 4)
    assert r.latency_ms is not None and r.latency_ms >= 0
    assert len(seen) == 1
    assert seen[0].headers["x-client-request-id"] == "corr-123"
    assert seen[0].headers["authorization"] == f"Bearer {KEY}"


def test_structured_uses_strict_json_schema():
    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"], "additionalProperties": False}

    def h(req):
        rf = json.loads(req.content)["response_format"]
        assert rf["type"] == "json_schema" and rf["json_schema"]["strict"] is True
        assert rf["json_schema"]["schema"] == schema and rf["json_schema"]["name"] == "out"
        return ok(completion('{"a": "x"}'))
    a, _ = make(h)
    r = a.generate_structured(call(output_schema=schema, output_schema_name="out"), api_key=Key(KEY), cancel=CancelToken())
    assert json.loads(r.text) == {"a": "x"}
    with pytest.raises(ProviderError) as e:
        a.generate_structured(call(), api_key=Key(KEY), cancel=CancelToken())
    assert e.value.category is ErrorCategory.BAD_REQUEST


def test_tool_call_is_proposal_only():
    tc = [{"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": '{"q": 1}'}}]

    def h(req):
        tools = json.loads(req.content)["tools"]
        assert tools[0]["function"]["name"] == "lookup"
        return ok(completion(content=None, finish="tool_calls", tool_calls=tc))
    a, _ = make(h)
    r = a.generate(call(tools=(ToolSpec("lookup", "d", {"type": "object", "properties": {}}),)),
                   api_key=Key(KEY), cancel=CancelToken())
    assert r.text == "" and r.finish_reason == "tool_calls"
    assert (r.tool_calls[0].call_id, r.tool_calls[0].name, r.tool_calls[0].arguments_json) == ("call_1", "lookup", '{"q": 1}')


def sse(events):
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"


def chunk(delta=None, finish=None, usage=None, choices=True):
    c = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-test-2025",
         "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}] if choices else []}
    if usage:
        c["usage"] = usage
    return c


def test_stream_with_usage_chunk():
    events = [chunk({"role": "assistant", "content": "He"}), chunk({"content": "llo"}), chunk(finish="stop"),
              chunk(choices=False, usage={"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9})]

    def h(req):
        body = json.loads(req.content)
        assert body["stream"] is True and body["stream_options"] == {"include_usage": True}
        return httpx.Response(200, text=sse(events), headers={"content-type": "text/event-stream", "x-request-id": "req_s"})
    a, seen = make(h)
    chunks = list(a.stream(call(), api_key=Key(KEY), cancel=CancelToken()))
    assert "".join(c.text_delta for c in chunks) == "Hello"
    last = chunks[-1]
    assert last.done and last.finish_reason == "stop" and last.usage.total_tokens == 9
    assert last.provider_request_id == "req_s" and last.model_id == "gpt-test-2025"
    assert seen[0].headers["x-client-request-id"] == "corr-123"


def test_stream_cancel_mid_stream_closes():
    events = [chunk({"content": "a"}), chunk({"content": "b"}), chunk({"content": "c"})]
    closed = []

    class Tracking(httpx.SyncByteStream):
        def __iter__(self):
            yield sse(events).encode()

        def close(self):
            closed.append(True)

    def h(req):
        return httpx.Response(200, stream=Tracking(), headers={"content-type": "text/event-stream"})
    a, _ = make(h)
    cancel = CancelToken()
    it = a.stream(call(), api_key=Key(KEY), cancel=cancel)
    got = [next(it).text_delta]
    cancel.cancel("kill_switch")
    with pytest.raises(ProviderError) as e:
        next(it)
    assert e.value.category is ErrorCategory.CANCELLED and got == ["a"]
    assert closed  # underlying HTTP response closed


def test_missing_key_never_calls_sdk():
    a, seen = make(lambda r: ok(completion()))
    for k in (None, Key(""), Key("   ")):
        for fn in (a.generate, a.generate_structured, a.stream):
            with pytest.raises(ProviderError) as e:
                fn(call(output_schema={"type": "object"}), api_key=k, cancel=CancelToken())
            assert e.value.category is ErrorCategory.NOT_CONFIGURED
    assert seen == []


def test_invalid_key_401():
    a, seen = make(lambda r: httpx.Response(401, json={"error": {"message": f"bad {KEY} {PROMPT}", "code": "invalid_api_key"}},
                                            headers={"x-request-id": "req_401"}))
    with pytest.raises(ProviderError) as e:
        a.generate(call(), api_key=Key(KEY), cancel=CancelToken())
    assert e.value.category is ErrorCategory.AUTH and not e.value.retryable
    assert e.value.provider_request_id == "req_401"
    assert KEY not in str(e.value) and PROMPT not in str(e.value) and KEY not in repr(e.value)


def test_timeout_and_connection():
    def boom(req):
        raise httpx.ReadTimeout("t", request=req)
    a, seen = make(boom)
    with pytest.raises(ProviderError) as e:
        a.generate(call(), api_key=Key(KEY), cancel=CancelToken())
    assert e.value.category is ErrorCategory.TIMEOUT and e.value.retryable and len(seen) == 1

    def down(req):
        raise httpx.ConnectError("c", request=req)
    a, _ = make(down)
    with pytest.raises(ProviderError) as e:
        a.generate(call(), api_key=Key(KEY), cancel=CancelToken())
    assert e.value.category is ErrorCategory.UNAVAILABLE


@pytest.mark.parametrize("headers,expected", [({"retry-after": "7"}, 7.0), ({"retry-after-ms": "1500"}, 1.5),
                                              ({"retry-after": "garbage"}, None), ({}, None)])
def test_429_retry_after_and_single_attempt(headers, expected):
    a, seen = make(lambda r: httpx.Response(429, json={"error": {"message": "slow"}}, headers=headers))
    with pytest.raises(ProviderError) as e:
        a.generate(call(), api_key=Key(KEY), cancel=CancelToken())
    assert e.value.category is ErrorCategory.RATE_LIMITED and e.value.retryable and e.value.retry_after == expected
    assert len(seen) == 1  # max_retries=0 honoured: the SDK did not retry a retryable status


def test_500_is_unavailable_single_attempt():
    a, seen = make(lambda r: httpx.Response(500, json={"error": {"message": "x"}}))
    with pytest.raises(ProviderError) as e:
        a.generate(call(), api_key=Key(KEY), cancel=CancelToken())
    assert e.value.category is ErrorCategory.UNAVAILABLE and len(seen) == 1


def test_400_bad_request_and_content_policy():
    a, _ = make(lambda r: httpx.Response(400, json={"error": {"message": PROMPT, "code": "context_length_exceeded"}}))
    with pytest.raises(ProviderError) as e:
        a.generate(call(), api_key=Key(KEY), cancel=CancelToken())
    assert e.value.category is ErrorCategory.BAD_REQUEST and PROMPT not in str(e.value)
    a, _ = make(lambda r: httpx.Response(400, json={"error": {"message": "m", "code": "content_policy_violation"}}))
    with pytest.raises(ProviderError) as e:
        a.generate(call(), api_key=Key(KEY), cancel=CancelToken())
    assert e.value.category is ErrorCategory.CONTENT_FILTER


def test_malformed_bodies():
    for resp in (httpx.Response(200, text="not json at all"),
                 httpx.Response(200, json={"id": "x", "choices": []}),
                 ok(completion(content=None)),
                 ok(completion(content=""))):
        a, _ = make(lambda r, resp=resp: resp)
        with pytest.raises(ProviderError) as e:
            a.generate(call(), api_key=Key(KEY), cancel=CancelToken())
        assert e.value.category is ErrorCategory.MALFORMED_RESPONSE, resp.text[:40]


def test_content_filter_and_refusal():
    a, _ = make(lambda r: ok(completion(content=None, finish="content_filter")))
    with pytest.raises(ProviderError) as e:
        a.generate(call(), api_key=Key(KEY), cancel=CancelToken())
    assert e.value.category is ErrorCategory.CONTENT_FILTER
    a, _ = make(lambda r: ok(completion(content=None, refusal="I can't")))
    with pytest.raises(ProviderError) as e:
        a.generate(call(), api_key=Key(KEY), cancel=CancelToken())
    assert e.value.category is ErrorCategory.CONTENT_FILTER


def test_stream_content_filter_and_http_error():
    ev = [chunk({"content": "x"}), chunk(finish="content_filter")]
    a, _ = make(lambda r: httpx.Response(200, text=sse(ev), headers={"content-type": "text/event-stream"}))
    it = a.stream(call(), api_key=Key(KEY), cancel=CancelToken())
    assert next(it).text_delta == "x"
    with pytest.raises(ProviderError) as e:
        next(it)
    assert e.value.category is ErrorCategory.CONTENT_FILTER
    a, _ = make(lambda r: httpx.Response(429, json={"error": {"message": "s"}}, headers={"retry-after": "2"}))
    with pytest.raises(ProviderError) as e:
        list(a.stream(call(), api_key=Key(KEY), cancel=CancelToken()))
    assert e.value.category is ErrorCategory.RATE_LIMITED and e.value.retry_after == 2.0


def test_estimate_usage_deterministic_and_conservative():
    a = OpenAIAdapter([desc()])
    c = call(messages=(Message("user", "x" * 400),))
    e1, e2 = a.estimate_usage(c), a.estimate_usage(c)
    assert e1 == e2 and e1.input_tokens >= 400 // 4 and e1.max_output_tokens == 100
    bigger = a.estimate_usage(call(messages=(Message("user", "x" * 400),), output_schema={"type": "object"}))
    assert bigger.input_tokens > e1.input_tokens


def test_unknown_model_rejected_without_http():
    a, seen = make(lambda r: ok(completion()))
    with pytest.raises(ProviderError) as e:
        a.generate(call(model_id="other"), api_key=Key(KEY), cancel=CancelToken())
    assert e.value.category is ErrorCategory.BAD_REQUEST and seen == []


def test_key_never_leaks(caplog):
    caplog.set_level(logging.DEBUG)
    a, _ = make(lambda r: httpx.Response(401, json={"error": {"message": f"{KEY} {PROMPT}"}}))
    with pytest.raises(ProviderError) as e:
        a.generate(call(), api_key=Key(KEY), cancel=CancelToken())
    ok_a, _ = make(lambda r: ok(completion()))
    ok_a.generate(call(), api_key=Key(KEY), cancel=CancelToken())
    for text in (str(e.value), repr(e.value), repr(a), repr(ok_a), caplog.text):
        assert KEY not in text
    assert PROMPT not in str(e.value) and PROMPT not in repr(e.value)
    assert e.value.__cause__ is None  # no chained SDK exception carrying the body


def test_health_probe_with_key_uses_models_retrieve():
    def h(req):
        assert req.url.path.endswith("/models/gpt-test")
        return httpx.Response(200, json={"id": "gpt-test", "object": "model", "created": 1, "owned_by": "openai"})
    a, seen = make(h)
    assert a.health_check(api_key=Key(KEY)).available and len(seen) == 1
    a, _ = make(lambda r: httpx.Response(401, json={"error": {"message": KEY}}))
    st = a.health_check(api_key=Key(KEY))
    assert not st.available and KEY not in st.detail
    assert not a.health_check(api_key=Key("")).available


def test_strict_mode_only_for_strict_compatible_schemas():
    """QA M4: OpenAI strict mode rejects optional properties and keywords such as maxLength; such schemas are sent with
    strict=false (the gateway validates every response itself)."""
    loose = {"type": "object", "properties": {"a": {"type": "string", "maxLength": 5}, "b": {"type": "integer"}},
             "required": ["a"], "additionalProperties": False}
    sent = []

    def h(req):
        sent.append(json.loads(req.content)["response_format"]["json_schema"]["strict"])
        return ok(completion('{"a": "x"}'))
    a, _ = make(h)
    a.generate_structured(call(output_schema=loose), api_key=Key(KEY), cancel=CancelToken())
    strict = {"type": "object", "properties": {"a": {"type": "array", "items": {"type": "object", "properties": {
        "x": {"type": "string", "enum": ["p", "q"]}}, "required": ["x"], "additionalProperties": False}}},
        "required": ["a"], "additionalProperties": False}
    a.generate_structured(call(output_schema=strict), api_key=Key(KEY), cancel=CancelToken())
    assert sent == [False, True]
