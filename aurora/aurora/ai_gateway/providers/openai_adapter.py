"""OpenAI provider adapter for the AURORA AI Gateway (Phase 2).

API choice: **Chat Completions** (``client.chat.completions``) of the official ``openai`` SDK (2.x).
It is the surface that, in the installed SDK, supports all required features at once and is also spoken by
most OpenAI-compatible providers/local servers (future sovereign adapters can reuse the mapping):
strict ``response_format={"type": "json_schema", ...}``, function tools, and streaming with a final usage chunk
(``stream_options={"include_usage": True}``). The Responses API was not chosen because it adds server-side
state/storage semantics (``store``) that the gateway deliberately does not want.

Security properties:
  * This is the ONLY module that imports ``openai`` and it does so lazily, so ``aurora`` imports without it.
  * One SDK client per call, ``api_key`` taken from the secret handle at call time, ``max_retries=0``
    (retries are the gateway's job, so the kill switch is re-checked before each attempt).
  * No key, prompt or response content is placed in exceptions, ``repr`` or logs. Error messages are fixed
    strings plus status code / provider request id.
  * Tool calls are returned as untrusted ``ProposedToolCall`` (raw JSON arguments); nothing is executed.
  * Models and prices come from constructor configuration only.
"""
from __future__ import annotations

import email.utils
import json
import math
import time
from typing import Any, Callable, Iterator, Mapping, Sequence

from aurora.ai_gateway.contracts import (
    CancelToken, ErrorCategory, HealthStatus, ModelDescriptor, ProposedToolCall, ProviderCall,
    ProviderError, ProviderResult, StreamChunk, Usage, UsageEstimate,
)

PROVIDER_ID = "openai"
CORRELATION_HEADER = "X-Client-Request-Id"
_MAX_RETRY_AFTER = 3600.0


def _sdk() -> Any:
    try:
        import openai  # noqa: PLC0415 - lazy by design
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise ProviderError(ErrorCategory.NOT_CONFIGURED, "openai SDK is not installed") from exc
    return openai


def _reveal(api_key: Any) -> str:
    """Extract the key from a SecretValue-like handle (or plain str). Returns '' when absent."""
    if api_key is None:
        return ""
    try:
        value = api_key.reveal() if hasattr(api_key, "reveal") else api_key
    except Exception:  # noqa: BLE001
        return ""
    return value.strip() if isinstance(value, str) else ""


def _parse_retry_after(headers: Any) -> float | None:
    try:
        ms = headers.get("retry-after-ms")
        if ms is not None:
            return max(0.0, min(float(ms) / 1000.0, _MAX_RETRY_AFTER))
        raw = headers.get("retry-after")
        if raw is None:
            return None
        try:
            return max(0.0, min(float(raw), _MAX_RETRY_AFTER))
        except ValueError:
            dt = email.utils.parsedate_to_datetime(raw)
            return max(0.0, min(dt.timestamp() - time.time(), _MAX_RETRY_AFTER))
    except Exception:  # noqa: BLE001 - unparsable header: no hint
        return None


def _usage(u: Any) -> Usage:
    if u is None:
        return Usage()
    details = getattr(u, "prompt_tokens_details", None)
    cached = getattr(details, "cached_tokens", None) if details is not None else None
    return Usage(input_tokens=getattr(u, "prompt_tokens", None), output_tokens=getattr(u, "completion_tokens", None),
                 total_tokens=getattr(u, "total_tokens", None), cached_input_tokens=cached)


def _normalise_error(exc: BaseException) -> ProviderError:
    """Map an SDK/httpx exception to ProviderError without copying provider/body text."""
    if isinstance(exc, ProviderError):
        return exc
    openai = _sdk()
    if isinstance(exc, openai.APITimeoutError):
        return ProviderError(ErrorCategory.TIMEOUT, "request timed out")
    if isinstance(exc, openai.APIConnectionError):
        return ProviderError(ErrorCategory.UNAVAILABLE, "connection error")
    if isinstance(exc, openai.APIStatusError):
        status = exc.status_code
        rid = getattr(exc, "request_id", None)
        code = str(getattr(exc, "code", "") or "")
        if status in (401, 403):
            return ProviderError(ErrorCategory.AUTH, f"http {status}", provider_request_id=rid)
        if status == 429:
            return ProviderError(ErrorCategory.RATE_LIMITED, "http 429", provider_request_id=rid,
                                 retry_after=_parse_retry_after(exc.response.headers))
        if status == 408:
            return ProviderError(ErrorCategory.TIMEOUT, "http 408", provider_request_id=rid)
        if status >= 500:
            return ProviderError(ErrorCategory.UNAVAILABLE, f"http {status}", provider_request_id=rid,
                                 retry_after=_parse_retry_after(exc.response.headers))
        if code in ("content_filter", "content_policy_violation"):
            return ProviderError(ErrorCategory.CONTENT_FILTER, f"http {status} content policy", provider_request_id=rid)
        if 400 <= status < 500:
            return ProviderError(ErrorCategory.BAD_REQUEST, f"http {status}", provider_request_id=rid)
    if isinstance(exc, (openai.APIResponseValidationError, json.JSONDecodeError, ValueError)):
        return ProviderError(ErrorCategory.MALFORMED_RESPONSE, "unparsable provider response")
    return ProviderError(ErrorCategory.UNKNOWN, type(exc).__name__)


class OpenAIAdapter:
    """``ProviderAdapter`` for the OpenAI API (Chat Completions)."""

    provider_id = PROVIDER_ID

    def __init__(self, models: Sequence[ModelDescriptor], *, base_url: str | None = None,
                 organization: str | None = None,
                 http_client_factory: Callable[[], Any] | None = None) -> None:
        descs: list[ModelDescriptor] = []
        for m in models:
            if m.provider_id != PROVIDER_ID:
                raise ValueError("model descriptor provider_id must be 'openai'")
            if m.location != "external":
                raise ValueError("OpenAI models are external")
            descs.append(m)
        if not descs:
            raise ValueError("at least one model must be configured")
        self._models = {m.model_id: m for m in descs}
        self._base_url = base_url
        self._organization = organization
        self._http_client_factory = http_client_factory

    def __repr__(self) -> str:  # never includes secrets
        return f"OpenAIAdapter(models={sorted(self._models)})"

    # --- metadata ---------------------------------------------------------------------------------------------
    def describe(self) -> tuple[ModelDescriptor, ...]:
        return tuple(self._models.values())

    def get_model_capabilities(self, model_id: str) -> ModelDescriptor:
        try:
            return self._models[model_id]
        except KeyError:
            raise ProviderError(ErrorCategory.BAD_REQUEST, "unknown model") from None

    def health_check(self, *, api_key: Any = None) -> HealthStatus:
        """Configuration-level check by default (SDK importable, models configured). Only when an api key handle
        is supplied does it do one lightweight ``models.retrieve`` of the first configured model, which sends no
        tenant data. Never raises; never includes credentials."""
        try:
            _sdk()
        except ProviderError:
            return HealthStatus(False, "openai SDK not installed")
        if api_key is None:
            return HealthStatus(True, "configured (no connectivity probe)")
        key = _reveal(api_key)
        if not key:
            return HealthStatus(False, "api key not configured")
        try:
            client = self._client(key, 5.0)
            try:
                client.models.retrieve(next(iter(self._models)))
            finally:
                client.close()
        except Exception as exc:  # noqa: BLE001
            return HealthStatus(False, f"probe failed: {_normalise_error(exc).category.value}")
        return HealthStatus(True, "reachable")

    def estimate_usage(self, call: ProviderCall) -> UsageEstimate:
        """Deterministic, conservative heuristic: ceil(chars/3) tokens (real English is ~4 chars/token, so this
        over-estimates), +4 per message framing, + schema/tool definitions serialised, +16 reply priming.
        Output is bounded by ``max_output_tokens``. Used only for reservation; settlement uses provider usage."""
        chars = sum(len(m.content) for m in call.messages)
        extra = 0
        if call.output_schema is not None:
            extra += len(json.dumps(call.output_schema, sort_keys=True, default=str))
        for t in call.tools:
            extra += len(t.name) + len(t.description) + len(json.dumps(dict(t.parameters), sort_keys=True, default=str))
        tokens = math.ceil((chars + extra) / 3) + 4 * len(call.messages) + 16
        return UsageEstimate(input_tokens=tokens, max_output_tokens=call.max_output_tokens)

    # --- calls ------------------------------------------------------------------------------------------------
    def generate(self, call: ProviderCall, *, api_key: Any, cancel: CancelToken) -> ProviderResult:
        return self._complete(call, api_key, cancel, structured=False)

    def generate_structured(self, call: ProviderCall, *, api_key: Any, cancel: CancelToken) -> ProviderResult:
        if call.output_schema is None:
            raise ProviderError(ErrorCategory.BAD_REQUEST, "output_schema required")
        return self._complete(call, api_key, cancel, structured=True)

    def stream(self, call: ProviderCall, *, api_key: Any, cancel: CancelToken) -> Iterator[StreamChunk]:
        key = self._require_key(api_key)
        self._require_model(call)
        if cancel.cancelled:
            raise ProviderError(ErrorCategory.CANCELLED, cancel.reason or "cancelled")
        return self._stream_iter(call, key, cancel)

    # --- internals --------------------------------------------------------------------------------------------
    def _require_key(self, api_key: Any) -> str:
        key = _reveal(api_key)
        if not key:
            raise ProviderError(ErrorCategory.NOT_CONFIGURED, "api key not configured")
        return key

    def _require_model(self, call: ProviderCall) -> None:
        if call.model_id not in self._models:
            raise ProviderError(ErrorCategory.BAD_REQUEST, "unknown model")

    def _client(self, key: str, timeout: float) -> Any:
        openai = _sdk()
        kwargs: dict[str, Any] = {"api_key": key, "max_retries": 0, "timeout": timeout}
        if self._base_url:
            kwargs["base_url"] = self._base_url
        if self._organization:
            kwargs["organization"] = self._organization
        if self._http_client_factory is not None:
            kwargs["http_client"] = self._http_client_factory()
        return openai.OpenAI(**kwargs)

    @staticmethod
    def _headers(call: ProviderCall) -> dict[str, str]:
        cid = (call.correlation_id or call.request_id or "").encode("ascii", "ignore").decode()[:128]
        return {CORRELATION_HEADER: cid} if cid else {}

    @staticmethod
    def _strict_compatible(schema: Any) -> bool:
        """True when OpenAI strict structured outputs accept ``schema``: every object lists all its properties in
        ``required`` and sets ``additionalProperties: false``, and no keyword outside the strict-mode subset is used.
        Otherwise the schema is sent with ``strict: false``; the gateway still validates every response itself."""
        allowed = {"type", "properties", "required", "additionalProperties", "items", "enum", "description",
                   "anyOf", "$defs", "$ref", "title"}
        if isinstance(schema, list):
            return all(OpenAIAdapter._strict_compatible(s) for s in schema)
        if not isinstance(schema, dict):
            return True
        if set(schema) - allowed:
            return False
        if schema.get("type") == "object" or "properties" in schema:
            props = schema.get("properties") or {}
            if schema.get("additionalProperties") is not False or set(schema.get("required") or ()) != set(props):
                return False
            if not all(OpenAIAdapter._strict_compatible(v) for v in props.values()):
                return False
        for key in ("items", "anyOf", "$defs"):
            sub = schema.get(key)
            if key == "$defs" and isinstance(sub, dict):
                if not all(OpenAIAdapter._strict_compatible(v) for v in sub.values()):
                    return False
            elif sub is not None and not OpenAIAdapter._strict_compatible(sub):
                return False
        return True

    @staticmethod
    def _params(call: ProviderCall, *, structured: bool) -> dict[str, Any]:
        p: dict[str, Any] = {
            "model": call.model_id,
            "messages": [{"role": m.role, "content": m.content} for m in call.messages],
            "max_completion_tokens": call.max_output_tokens,
        }
        if call.temperature is not None:
            p["temperature"] = call.temperature
        if structured:
            p["response_format"] = {"type": "json_schema", "json_schema": {
                "name": call.output_schema_name, "schema": dict(call.output_schema or {}),
                "strict": OpenAIAdapter._strict_compatible(call.output_schema or {})}}
        if call.tools:
            p["tools"] = [{"type": "function", "function": {
                "name": t.name, "description": t.description, "parameters": dict(t.parameters)}} for t in call.tools]
        return p

    def _complete(self, call: ProviderCall, api_key: Any, cancel: CancelToken, *, structured: bool) -> ProviderResult:
        key = self._require_key(api_key)
        self._require_model(call)
        if cancel.cancelled:
            raise ProviderError(ErrorCategory.CANCELLED, cancel.reason or "cancelled")
        client = self._client(key, call.timeout_seconds)
        started = time.monotonic()
        try:
            raw = client.chat.completions.with_raw_response.create(
                **self._params(call, structured=structured), extra_headers=self._headers(call))
            rid = raw.headers.get("x-request-id")
            try:
                resp = raw.parse()
            except Exception as exc:  # noqa: BLE001
                err = _normalise_error(exc)
                err.provider_request_id = rid
                raise err from None
            return self._to_result(resp, rid, started)
        except ProviderError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _normalise_error(exc) from None
        finally:
            client.close()

    @staticmethod
    def _to_result(resp: Any, rid: str | None, started: float) -> ProviderResult:
        choices = getattr(resp, "choices", None)
        if not choices:
            raise ProviderError(ErrorCategory.MALFORMED_RESPONSE, "no choices", provider_request_id=rid)
        choice = choices[0]
        msg = choice.message
        finish = choice.finish_reason
        if finish == "content_filter":
            raise ProviderError(ErrorCategory.CONTENT_FILTER, "blocked by provider content filter",
                                provider_request_id=rid)
        if getattr(msg, "refusal", None):
            raise ProviderError(ErrorCategory.CONTENT_FILTER, "model refused", provider_request_id=rid)
        calls = tuple(ProposedToolCall(call_id=tc.id, name=tc.function.name, arguments_json=tc.function.arguments)
                      for tc in (getattr(msg, "tool_calls", None) or []) if getattr(tc, "type", "function") == "function")
        text = msg.content
        if (text is None or text == "") and not calls:
            raise ProviderError(ErrorCategory.MALFORMED_RESPONSE, "empty response", provider_request_id=rid)
        return ProviderResult(text=text or "", tool_calls=calls, finish_reason=finish, usage=_usage(resp.usage),
                              provider_request_id=rid, model_id=getattr(resp, "model", None),
                              latency_ms=(time.monotonic() - started) * 1000.0)

    def _stream_iter(self, call: ProviderCall, key: str, cancel: CancelToken) -> Iterator[StreamChunk]:
        client = self._client(key, call.timeout_seconds)
        stream = None
        try:
            params = self._params(call, structured=False)
            params.pop("tools", None)  # streaming is text-only in the gateway; tools are never proposed via stream
            try:
                raw = client.chat.completions.with_raw_response.create(
                    **params, stream=True, stream_options={"include_usage": True},
                    extra_headers=self._headers(call))
                rid = raw.headers.get("x-request-id")
                stream = raw.parse()
            except Exception as exc:  # noqa: BLE001
                raise _normalise_error(exc) from None
            finish: str | None = None
            model: str | None = None
            usage: Usage | None = None
            produced = False
            try:
                for ev in stream:
                    if cancel.cancelled:
                        raise ProviderError(ErrorCategory.CANCELLED, cancel.reason or "cancelled",
                                            provider_request_id=rid)
                    model = getattr(ev, "model", None) or model
                    if getattr(ev, "usage", None) is not None:
                        usage = _usage(ev.usage)
                    for ch in getattr(ev, "choices", None) or []:
                        if ch.finish_reason:
                            if ch.finish_reason == "content_filter":
                                raise ProviderError(ErrorCategory.CONTENT_FILTER, "blocked by provider content filter",
                                                    provider_request_id=rid)
                            finish = ch.finish_reason
                        delta = getattr(ch, "delta", None)
                        text = getattr(delta, "content", None) if delta is not None else None
                        if text:
                            produced = True
                            yield StreamChunk(text_delta=text, provider_request_id=rid, model_id=model)
            except ProviderError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise _normalise_error(exc) from None
            if cancel.cancelled:
                raise ProviderError(ErrorCategory.CANCELLED, cancel.reason or "cancelled", provider_request_id=rid)
            if not produced and finish is None:
                raise ProviderError(ErrorCategory.MALFORMED_RESPONSE, "empty stream", provider_request_id=rid)
            yield StreamChunk(done=True, finish_reason=finish, usage=usage, provider_request_id=rid, model_id=model)
        finally:
            try:
                if stream is not None:
                    stream.close()
            finally:
                client.close()
