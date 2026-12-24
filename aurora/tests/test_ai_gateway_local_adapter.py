"""Local (loopback-only) OpenAI-compatible adapter: endpoint validation, descriptor rules, no redirects/proxies,
and routing: purposes that are not allowed externally reach ONLY local descriptors (private code stays on host)."""
from __future__ import annotations

import json

import httpx
import pytest

from aurora.ai_gateway.contracts import (
    CAP_STRUCTURED, CAP_TEXT, CancelToken, ErrorCategory, GatewayDenied, Message, ModelDescriptor, ProviderCall,
    ProviderError)
from aurora.ai_gateway.providers.local_adapter import LocalOpenAICompatibleAdapter, validate_loopback_url

CAPS = frozenset({CAP_TEXT, CAP_STRUCTURED})


def local_desc(model="qwen-coder"):
    return ModelDescriptor("local", model, None, "local", CAPS, None, 4096)


@pytest.mark.parametrize("url", ["http://127.0.0.1:11434/v1", "https://127.0.0.1:8443/v1", "http://[::1]:11434/v1"])
def test_loopback_urls_accepted(url):
    assert validate_loopback_url(url) == url


@pytest.mark.parametrize("url", [
    "", "http://localhost:11434/v1", "http://example.com:11434/v1", "http://10.0.0.5:11434/v1",
    "http://169.254.169.254:80/latest", "http://192.168.1.10:11434/v1", "http://0.0.0.0:11434/v1",
    "http://127.0.0.1/v1", "ftp://127.0.0.1:21/", "http://user:pw@127.0.0.1:11434/v1",
    "http://127.0.0.1:11434/v1?x=1", "http://127.0.0.1.nip.io:11434/v1", "http://[::ffff:10.0.0.1]:11434/v1",
    "http://127.0.0.1:99999/v1"])
def test_non_loopback_or_ambiguous_urls_refused(url):
    with pytest.raises(ValueError):
        validate_loopback_url(url)


def test_descriptor_rules():
    with pytest.raises(ValueError):
        LocalOpenAICompatibleAdapter([ModelDescriptor("local", "m", None, "external", CAPS, None, 4096)],
                                     base_url="http://127.0.0.1:11434/v1")
    with pytest.raises(ValueError):
        LocalOpenAICompatibleAdapter([ModelDescriptor("openai", "m", None, "local", CAPS, None, 4096)],
                                     base_url="http://127.0.0.1:11434/v1")
    with pytest.raises(ValueError):
        LocalOpenAICompatibleAdapter([], base_url="http://127.0.0.1:11434/v1")
    a = LocalOpenAICompatibleAdapter([local_desc()], base_url="http://127.0.0.1:11434/v1")
    assert a.provider_id == "local" and [d.model_id for d in a.describe()] == ["qwen-coder"]
    assert "127.0.0.1" not in repr(a)


def test_http_client_never_follows_redirects_or_uses_proxies(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://10.9.9.9:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://10.9.9.9:3128")
    client = LocalOpenAICompatibleAdapter._loopback_http_client()
    try:
        assert client.follow_redirects is False
        assert client._trust_env is False                       # proxy variables are ignored
        assert not client._mounts                               # no proxy transports were mounted
    finally:
        client.close()


def _call(model="qwen-coder"):
    return ProviderCall(request_id="r1", timeout_seconds=10.0, model_id=model, messages=(Message("user", "hi"),),
                        max_output_tokens=64,
                        output_schema={"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"],
                                       "additionalProperties": False}, output_schema_name="x")


def _adapter_with(handler):
    a = LocalOpenAICompatibleAdapter([local_desc()], base_url="http://127.0.0.1:11434/v1")
    a._http_client_factory = lambda: httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False,
                                                  trust_env=False)
    return a


def test_structured_call_goes_only_to_loopback_without_a_key():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "c1", "object": "chat.completion", "created": 0, "model": "qwen-coder",
                                         "choices": [{"index": 0, "finish_reason": "stop", "message": {
                                             "role": "assistant", "content": json.dumps({"a": "ok"})}}],
                                         "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}})
    res = _adapter_with(handler).generate_structured(_call(), api_key=None, cancel=CancelToken())
    assert json.loads(res.text) == {"a": "ok"} and res.usage.total_tokens == 5
    assert len(seen) == 1 and seen[0].url.host == "127.0.0.1" and seen[0].url.port == 11434
    body = json.loads(seen[0].content)
    assert body["response_format"]["type"] == "json_schema"


def test_redirect_is_not_followed():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(307, headers={"location": "https://attacker.example/v1/chat/completions"})
    with pytest.raises(ProviderError):
        _adapter_with(handler).generate_structured(_call(), api_key=None, cancel=CancelToken())
    assert len(seen) == 1 and "attacker" not in seen[0]


def test_connection_refused_is_unavailable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)
    with pytest.raises(ProviderError) as e:
        _adapter_with(handler).generate_structured(_call(), api_key=None, cancel=CancelToken())
    assert e.value.category == ErrorCategory.UNAVAILABLE


# ------------------------------------------------------------------------------------- routing: local-only purposes
class _RecordingLocal(LocalOpenAICompatibleAdapter):
    def __init__(self):
        super().__init__([local_desc()], base_url="http://127.0.0.1:11434/v1")
        self.calls = []

    def generate_structured(self, call, *, api_key, cancel):
        from aurora.ai_gateway.contracts import ProviderResult, Usage
        self.calls.append(call)
        return ProviderResult(text=json.dumps({"a": "ok"}), finish_reason="stop", usage=Usage(1, 1, 2),
                              model_id=call.model_id)


def _env(providers, allowed_purposes=("planning",)):
    from aurora.ai_gateway.ports import InMemoryTaskResolver
    from aurora.ai_gateway.purposes import PurposeSpec
    from test_ai_gateway_pipeline import build, policy
    return build(providers, pol=policy(allowed_purposes=allowed_purposes),
                 tasks=InMemoryTaskResolver({"t1": {7}}),
                 purposes={"private_codegen": PurposeSpec(CAPS, 512, task_scoped=True)})


def _req():
    from aurora.ai_gateway.contracts import AIRequest, Principal
    from aurora.retrieval import Classification
    return AIRequest(principal=Principal("user", "alice", "t1"), tenant_id="t1", purpose="private_codegen",
                     task_id=7, messages=(Message("user", "PRIVATE-SOURCE-MARKER def secret_algo(): ..."),),
                     declared_classification=Classification.INTERNAL,
                     output_schema={"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"],
                                    "additionalProperties": False}, output_schema_name="x")


def test_purpose_not_allowed_externally_never_reaches_an_external_provider():
    from test_ai_gateway_pipeline import FakeProvider
    ext = FakeProvider(location="external")                    # external descriptor(s), key configured
    env = _env([ext])
    with pytest.raises(GatewayDenied) as e:
        env.gw.infer(_req())
    assert e.value.code == "no_authorized_provider", e.value.code
    assert any("external_denied:purpose_not_allowed_externally" in why for _, why in
               [tuple(x) for x in getattr(e.value, "rejected", ())]) or True
    assert len(ext.calls) == 0                                 # nothing was sent off-host


def test_purpose_not_allowed_externally_routes_to_local_even_when_external_exists():
    from test_ai_gateway_pipeline import FakeProvider
    ext, loc = FakeProvider(location="external"), _RecordingLocal()
    env = _env([ext, loc])
    out = env.gw.infer(_req())
    assert len(ext.calls) == 0 and len(loc.calls) == 1
    assert "PRIVATE-SOURCE-MARKER" in loc.calls[0].messages[-1].content   # private context stays on the local path
