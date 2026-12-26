"""Local (on-host) OpenAI-compatible provider adapter: Ollama, llama.cpp server, LM Studio, vLLM on loopback.

Why it exists: private repository context (engineering analysis and code generation) must never leave the host
(owner security directive "External Data Egress Firewall"). Those purposes are therefore not in the external purpose
list, so routing only accepts descriptors with ``location == "local"``. ``OpenAIAdapter`` refuses non-external
models by design, so local inference gets its own adapter that reuses the Chat Completions mapping.

Security properties (in addition to those of ``OpenAIAdapter``):
  * The endpoint must be ``http(s)://127.0.0.1`` or ``http(s)://[::1]`` with an explicit port. Host names (including
    ``localhost``) are refused, so no DNS resolution (and no DNS rebinding) can redirect traffic off the host.
  * The HTTP client never follows redirects and ignores proxy environment variables (``trust_env=False``), so an
    ``HTTP(S)_PROXY`` setting cannot route the private payload elsewhere.
  * Every model descriptor must be ``location="local"`` and ``provider_id="local"``.
  * No API key is required (the gateway passes none for local descriptors); a placeholder is sent because the SDK
    insists on one. A configured key handle is still honoured.
"""
from __future__ import annotations

import ipaddress
import threading
from typing import Any, Sequence
from urllib.parse import urlsplit

from aurora.ai_gateway.contracts import CancelToken, ModelDescriptor, ProviderCall, ProviderError, ErrorCategory, ProviderResult
from aurora.ai_gateway.providers.openai_adapter import OpenAIAdapter, _reveal

PROVIDER_ID = "local"
_PLACEHOLDER_KEY = "local-no-key"


def validate_loopback_url(url: str) -> str:
    """Return the normalised base URL, or raise ValueError when it is not an explicit loopback address."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("local provider base_url is required")
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https"):
        raise ValueError("local provider base_url must use http or https")
    if parts.username or parts.password:
        raise ValueError("local provider base_url must not contain credentials")
    if parts.query or parts.fragment:
        raise ValueError("local provider base_url must not contain a query or fragment")
    host = parts.hostname or ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        raise ValueError("local provider host must be a loopback IP literal (127.0.0.1 or ::1), not a name") from None
    if not ip.is_loopback:
        raise ValueError("local provider host must be a loopback address")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("local provider port is invalid") from None
    if port is None:
        raise ValueError("local provider base_url must name an explicit port")
    return url.strip()


class LocalOpenAICompatibleAdapter(OpenAIAdapter):
    """``ProviderAdapter`` for an OpenAI-compatible inference server running on this host (loopback only)."""

    provider_id = PROVIDER_ID

    def __init__(self, models: Sequence[ModelDescriptor], *, base_url: str) -> None:   # noqa: D107
        descs: list[ModelDescriptor] = []
        for m in models:
            if m.provider_id != PROVIDER_ID:
                raise ValueError("model descriptor provider_id must be 'local'")
            if m.location != "local":
                raise ValueError("local adapter models must have location 'local'")
            descs.append(m)
        if not descs:
            raise ValueError("at least one model must be configured")
        self._models = {m.model_id: m for m in descs}
        self._base_url = validate_loopback_url(base_url)
        self._organization = None
        self._http_client_factory = self._loopback_http_client

    def __repr__(self) -> str:
        return f"LocalOpenAICompatibleAdapter(models={sorted(self._models)})"

    @staticmethod
    def _loopback_http_client() -> Any:
        import httpx  # noqa: PLC0415 - dependency of the openai SDK, imported lazily like it
        return httpx.Client(follow_redirects=False, trust_env=False)

    def _require_key(self, api_key: Any) -> str:
        return _reveal(api_key) or _PLACEHOLDER_KEY

    # Cancellation: the blocking request runs in the calling thread; ``cancel`` closes its HTTP client from another
    # thread, which aborts the socket read. What cannot be interrupted: the model server may keep computing until it
    # notices the closed connection (server side, outside this process).
    _tls = threading.local()

    def _client(self, key: str, timeout: float) -> Any:
        client = super()._client(key, timeout)
        cancel = getattr(self._tls, "cancel", None)
        if cancel is not None:
            cancel.on_cancel(client.close)
        return client

    def _complete(self, call: ProviderCall, api_key: Any, cancel: CancelToken, *, structured: bool) -> ProviderResult:
        self._tls.cancel = cancel
        try:
            res = super()._complete(call, api_key, cancel, structured=structured)
        except ProviderError:
            raise
        finally:
            self._tls.cancel = None
        if cancel.cancelled:
            raise ProviderError(ErrorCategory.CANCELLED, cancel.reason or "cancelled")
        return res


__all__ = ["LocalOpenAICompatibleAdapter", "PROVIDER_ID", "validate_loopback_url"]
