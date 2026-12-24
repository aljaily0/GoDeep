"""Hosted OpenAI-compatible provider adapters: Gemini, Groq, OpenRouter.

All three reuse the ``OpenAIAdapter`` Chat Completions mapping (the openai SDK pointed at the provider's
OpenAI-compatible endpoint), so error normalisation, usage metadata, timeouts and cancellation are identical.

Endpoint choices (fixed, documented):
  * Gemini:     https://generativelanguage.googleapis.com/v1beta/openai/   Google's officially supported OpenAI
                compatibility layer for the Gemini API (instead of a bespoke REST client).
  * Groq:       https://api.groq.com/openai/v1                              Groq's OpenAI-compatible API.
  * OpenRouter: https://openrouter.ai/api/v1                                OpenRouter's OpenAI-compatible API.

Security properties (in addition to those of ``OpenAIAdapter``):
  * The base URL host is PINNED to the official host: https only, no credentials/query, no other host. A ``base_url``
    argument is accepted only when it equals the official URL (so configuration cannot redirect traffic or keys).
  * The HTTP client never follows redirects, ignores proxy environment variables (``trust_env=False``) and a request
    hook refuses any request whose scheme/host differs from the pinned one (defence in depth).
  * Descriptors must be ``location="external"`` with this adapter's ``provider_id``.
  * Structured output / tools are sent ONLY when the model's descriptor declares the capability; otherwise the call
    is refused as ``bad_request`` (never silently downgraded).
  * ``max_tokens`` is used (not ``max_completion_tokens``) because it is accepted by every OpenAI-compatible server.
  * Calls only ever happen after the gateway's Egress Firewall approved the exact outbound messages; these adapters
    are not an authorisation point and must not be called directly with private data.
"""
from __future__ import annotations

from typing import Any, Iterator, Sequence
from urllib.parse import urlsplit

from aurora.ai_gateway.contracts import (
    CAP_STRUCTURED, CAP_TOOLS, CancelToken, ErrorCategory, ModelDescriptor, ProviderCall, ProviderError,
    ProviderResult, StreamChunk)
from aurora.ai_gateway.providers.openai_adapter import OpenAIAdapter

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


def validate_pinned_url(url: str | None, official: str) -> str:
    """Return ``official`` when ``url`` is None or identical to it (modulo a trailing slash); otherwise ValueError."""
    if url is None:
        return official
    if not isinstance(url, str):
        raise ValueError("base_url must be text")
    a, b = urlsplit(url.strip()), urlsplit(official)
    if a.scheme != "https" or a.username or a.password or a.query or a.fragment:
        raise ValueError("base_url must be a plain https URL")
    try:
        port = a.port
    except ValueError:
        raise ValueError("base_url port is invalid") from None
    if (a.hostname or "").lower() != b.hostname or port not in (None, 443) or a.path.rstrip("/") != b.path.rstrip("/"):
        raise ValueError("base_url does not match the pinned official endpoint")
    return official


class HostedOpenAICompatibleAdapter(OpenAIAdapter):
    """Base class. Subclasses fix ``provider_id`` and ``OFFICIAL_BASE_URL``."""

    provider_id = ""
    OFFICIAL_BASE_URL = ""
    VERIFY_MODEL_IDENTITY = False

    def __init__(self, models: Sequence[ModelDescriptor], *, base_url: str | None = None,
                 transport: Any = None) -> None:     # noqa: D107 - ``transport``: httpx transport, tests only
        descs: list[ModelDescriptor] = []
        for m in models:
            if m.provider_id != self.provider_id:
                raise ValueError(f"model descriptor provider_id must be {self.provider_id!r}")
            if m.location != "external":
                raise ValueError("hosted provider models must have location 'external'")
            descs.append(m)
        if not descs:
            raise ValueError("at least one model must be configured")
        self._models = {m.model_id: m for m in descs}
        self._base_url = validate_pinned_url(base_url, self.OFFICIAL_BASE_URL)
        self._organization = None
        self._transport = transport
        self._http_client_factory = self._pinned_http_client

    @property
    def host(self) -> str:
        return urlsplit(self._base_url).hostname or ""

    def __repr__(self) -> str:
        return f"{type(self).__name__}(models={sorted(self._models)})"

    def _pinned_http_client(self) -> Any:
        import httpx  # noqa: PLC0415 - dependency of the openai SDK, imported lazily like it
        host = self.host

        def _guard(request: "httpx.Request") -> None:
            if request.url.scheme != "https" or (request.url.host or "").lower() != host:
                raise httpx.RequestError("request host is not the pinned provider host")

        kw: dict[str, Any] = {"follow_redirects": False, "trust_env": False, "event_hooks": {"request": [_guard]}}
        if self._transport is not None:
            kw["transport"] = self._transport
        return httpx.Client(**kw)

    # ---- capability gating (never assume a model supports a feature)
    def _gate(self, call: ProviderCall, *, structured: bool) -> None:
        self._require_model(call)
        d = self._models[call.model_id]
        if (structured or call.output_schema is not None) and CAP_STRUCTURED not in d.capabilities:
            raise ProviderError(ErrorCategory.BAD_REQUEST, "model does not declare structured output")
        if call.tools and CAP_TOOLS not in d.capabilities:
            raise ProviderError(ErrorCategory.BAD_REQUEST, "model does not declare tool calling")

    @staticmethod
    def _params(call: ProviderCall, *, structured: bool) -> dict[str, Any]:
        p = OpenAIAdapter._params(call, structured=structured)
        p["max_tokens"] = p.pop("max_completion_tokens")
        return p

    def _complete(self, call: ProviderCall, api_key: Any, cancel: CancelToken, *, structured: bool) -> ProviderResult:
        self._gate(call, structured=structured)
        res = super()._complete(call, api_key, cancel, structured=structured)
        if self.VERIFY_MODEL_IDENTITY and res.model_id != call.model_id:
            raise ProviderError(ErrorCategory.MALFORMED_RESPONSE, "returned model differs from requested model",
                                provider_request_id=res.provider_request_id)
        return res

    def stream(self, call: ProviderCall, *, api_key: Any, cancel: CancelToken) -> Iterator[StreamChunk]:
        self._gate(call, structured=False)
        inner = super().stream(call, api_key=api_key, cancel=cancel)
        if not self.VERIFY_MODEL_IDENTITY:
            return inner

        def checked() -> Iterator[StreamChunk]:
            for ch in inner:
                if ch.model_id and ch.model_id != call.model_id:
                    raise ProviderError(ErrorCategory.MALFORMED_RESPONSE, "returned model differs from requested model")
                yield ch
        return checked()


class GeminiAdapter(HostedOpenAICompatibleAdapter):
    provider_id = "gemini"
    OFFICIAL_BASE_URL = GEMINI_BASE_URL


class GroqAdapter(HostedOpenAICompatibleAdapter):
    provider_id = "groq"
    OFFICIAL_BASE_URL = GROQ_BASE_URL


class OpenRouterAdapter(HostedOpenAICompatibleAdapter):
    """OpenRouter routes to many upstream providers, so it is restricted to an explicit model allow-list (the
    configured descriptors), asks for no data collection and no provider fallbacks, and verifies that the model that
    answered is exactly the model that was requested."""

    provider_id = "openrouter"
    OFFICIAL_BASE_URL = OPENROUTER_BASE_URL
    VERIFY_MODEL_IDENTITY = True

    @staticmethod
    def _params(call: ProviderCall, *, structured: bool) -> dict[str, Any]:
        p = HostedOpenAICompatibleAdapter._params(call, structured=structured)
        p["extra_body"] = {"provider": {"data_collection": "deny", "allow_fallbacks": False}}
        return p


__all__ = ["GEMINI_BASE_URL", "GROQ_BASE_URL", "GeminiAdapter", "GroqAdapter", "HostedOpenAICompatibleAdapter",
           "OPENROUTER_BASE_URL", "OpenRouterAdapter", "validate_pinned_url"]
