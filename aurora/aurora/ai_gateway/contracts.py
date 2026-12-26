"""AURORA AI Gateway — shared, provider-independent contracts (Phase 2).

This module is the binding interface between the gateway pipeline, provider adapters and callers.
It defines data only: no network, no SDK imports, no policy. Provider SDKs live exclusively in
``aurora.ai_gateway.providers.<name>`` adapters.

Security invariants carried by these types:
  * Model output is untrusted data. ``ProviderResult`` / ``AIResult`` carry no permission, grant or
    approval fields; proposed tool calls are proposals only and are never executed by the gateway.
  * Credentials never appear here: adapters receive a ``SecretValue`` handle at call time.
  * Usage reported by a provider is kept separate from the gateway's own estimate; nothing a model or
    agent says about its own cost is trusted.
"""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterator, Literal, Mapping, Protocol, runtime_checkable

from aurora.retrieval import Classification

# --- capabilities -------------------------------------------------------------------------------------------------
CAP_TEXT = "text"
CAP_STRUCTURED = "structured_output"
CAP_TOOLS = "tool_calling"
CAP_STREAMING = "streaming"
CAPABILITIES = frozenset({CAP_TEXT, CAP_STRUCTURED, CAP_TOOLS, CAP_STREAMING})

Location = Literal["external", "local"]
PrincipalKind = Literal["user", "agent", "service"]
Role = Literal["system", "user", "assistant"]


@dataclass(frozen=True)
class Pricing:
    """Configured (not provider-reported) prices, per one million tokens. ``None`` = unknown."""
    currency: str = "USD"
    input_per_mtok: float | None = None
    output_per_mtok: float | None = None
    cached_input_per_mtok: float | None = None


@dataclass(frozen=True)
class ModelDescriptor:
    """What one model of one provider declares. Only adapters that really work may register descriptors."""
    provider_id: str
    model_id: str
    model_version: str | None
    location: Location
    capabilities: frozenset[str]
    context_window: int | None
    max_output_tokens: int | None
    data_handling: Mapping[str, str] = field(default_factory=dict)   # e.g. retention, training_use, region
    pricing: Pricing = field(default_factory=Pricing)
    config_requirements: tuple[str, ...] = ()                       # names of settings/secrets it needs
    quality_tier: Literal["standard", "high"] = "standard"

    @property
    def supports_structured(self) -> bool:
        return CAP_STRUCTURED in self.capabilities

    @property
    def supports_tools(self) -> bool:
        return CAP_TOOLS in self.capabilities

    @property
    def supports_streaming(self) -> bool:
        return CAP_STREAMING in self.capabilities


@dataclass(frozen=True)
class Message:
    role: Role
    content: str
    trusted: bool = True      # False for user-supplied / retrieved / tool-output text (prompt-injection screening)


@dataclass(frozen=True)
class ToolSpec:
    """A tool the model MAY propose to call. ``parameters`` is a JSON Schema object (strict subset)."""
    name: str
    description: str
    parameters: Mapping[str, Any]


@dataclass(frozen=True)
class ProviderCall:
    """The fully authorised, already-redacted request handed to an adapter. Built only by the gateway."""
    request_id: str
    model_id: str
    messages: tuple[Message, ...]
    max_output_tokens: int
    timeout_seconds: float
    temperature: float | None = None
    output_schema: Mapping[str, Any] | None = None       # JSON Schema for structured output
    output_schema_name: str = "aurora_output"
    tools: tuple[ToolSpec, ...] = ()
    correlation_id: str = ""


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_input_tokens: int | None = None
    reported_cost: float | None = None        # only if the provider itself reports a cost
    reported_currency: str | None = None


@dataclass(frozen=True)
class UsageEstimate:
    input_tokens: int
    max_output_tokens: int


@dataclass(frozen=True)
class ProposedToolCall:
    """Untrusted proposal from a model. Never executed by the gateway; callers must use ToolGateway."""
    call_id: str
    name: str
    arguments_json: str


@dataclass(frozen=True)
class ProviderResult:
    text: str
    tool_calls: tuple[ProposedToolCall, ...] = ()
    finish_reason: str | None = None
    usage: Usage = field(default_factory=Usage)
    provider_request_id: str | None = None
    model_id: str | None = None               # model identifier echoed by the provider
    latency_ms: float | None = None


@dataclass(frozen=True)
class StreamChunk:
    text_delta: str = ""
    done: bool = False
    finish_reason: str | None = None
    usage: Usage | None = None                # usually only on the final chunk
    provider_request_id: str | None = None
    model_id: str | None = None


@dataclass(frozen=True)
class HealthStatus:
    available: bool
    detail: str = ""                          # never contains credentials


class ErrorCategory(str, Enum):
    AUTH = "auth"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    BAD_REQUEST = "bad_request"
    CONTENT_FILTER = "content_filter"
    MALFORMED_RESPONSE = "malformed_response"
    CANCELLED = "cancelled"
    NOT_CONFIGURED = "not_configured"
    UNKNOWN = "unknown"


RETRYABLE = frozenset({ErrorCategory.RATE_LIMITED, ErrorCategory.TIMEOUT, ErrorCategory.UNAVAILABLE})


class ProviderError(Exception):
    """Normalised provider failure. ``message`` must never contain credentials or prompt content."""

    def __init__(self, category: ErrorCategory, message: str = "", *, retry_after: float | None = None,
                 provider_request_id: str | None = None) -> None:
        super().__init__(f"{category.value}: {message}"[:300])
        self.category = category
        self.retry_after = retry_after
        self.provider_request_id = provider_request_id

    @property
    def retryable(self) -> bool:
        return self.category in RETRYABLE


class CancelToken:
    """Cooperative cancellation shared by the gateway and an adapter (checked between chunks/attempts)."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self.reason = ""
        self._callbacks: list = []
        self._cb_lock = threading.Lock()

    def cancel(self, reason: str = "cancelled") -> None:
        self.reason = reason
        self._event.set()
        with self._cb_lock:
            cbs, self._callbacks = self._callbacks, []
        for cb in cbs:                      # e.g. close the HTTP client of an in-flight request; never raises
            try:
                cb()
            except Exception:               # noqa: BLE001
                pass

    def on_cancel(self, callback) -> None:
        """Run ``callback`` once when cancelled (immediately if already cancelled). Used by adapters to abandon a
        blocking request."""
        with self._cb_lock:
            if not self._event.is_set():
                self._callbacks.append(callback)
                return
        try:
            callback()
        except Exception:                   # noqa: BLE001
            pass

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()


@runtime_checkable
class ProviderAdapter(Protocol):
    """Provider-independent adapter contract. ``api_key`` is a SecretValue-like handle (``reveal()``)."""
    provider_id: str

    def describe(self) -> tuple[ModelDescriptor, ...]: ...
    def get_model_capabilities(self, model_id: str) -> ModelDescriptor: ...
    def health_check(self) -> HealthStatus: ...
    def estimate_usage(self, call: ProviderCall) -> UsageEstimate: ...
    def generate(self, call: ProviderCall, *, api_key: Any, cancel: CancelToken) -> ProviderResult: ...
    def generate_structured(self, call: ProviderCall, *, api_key: Any, cancel: CancelToken) -> ProviderResult: ...
    def stream(self, call: ProviderCall, *, api_key: Any, cancel: CancelToken) -> Iterator[StreamChunk]: ...


# --- gateway-level request/response ------------------------------------------------------------------------------
@dataclass(frozen=True)
class Principal:
    """Authenticated caller, constructed by the hosting service from its own authentication (never from input)."""
    kind: PrincipalKind
    id: str                                   # user id, "agent_id@version", or service name
    tenant_id: str                            # authenticated tenant scope of the caller

    @property
    def ref(self) -> str:
        return f"{self.kind}:{self.id}"


@dataclass(frozen=True)
class AIRequest:
    principal: Principal
    tenant_id: str
    purpose: str                              # registered purpose, e.g. "planning", "task_output", "software_codegen"
    messages: tuple[Message, ...]
    declared_classification: Classification
    required_capabilities: frozenset[str] = frozenset({CAP_TEXT})
    output_schema: Mapping[str, Any] | None = None
    output_schema_name: str = "aurora_output"
    tools: tuple[ToolSpec, ...] = ()
    max_output_tokens: int = 1024
    timeout_seconds: float = 30.0
    temperature: float | None = None
    quality_tier: Literal["standard", "high"] = "standard"
    latency: Literal["interactive", "batch"] = "interactive"
    task_id: int | None = None
    execution_id: str | None = None
    agent_id: str | None = None               # "agent_id@version" when principal.kind == "agent"
    prompt_name: str | None = None
    prompt_version: int | None = None
    trace_id: str = ""
    request_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    # Only for purpose "public_knowledge": the Egress Firewall category of the (already normalised) public query.
    egress_category: str | None = None


@dataclass(frozen=True)
class RoutingDecision:
    provider_id: str
    model_id: str
    location: Location
    reasons: tuple[str, ...]                  # deterministic, human-readable reasons (also for rejections)
    rejected: tuple[tuple[str, str], ...] = ()  # (provider/model, reason)


@dataclass(frozen=True)
class AIResult:
    """Untrusted model output plus provenance. Contains no authorisation of any kind."""
    request_id: str
    text: str
    structured: Any | None
    tool_calls: tuple[ProposedToolCall, ...]
    provenance: Mapping[str, Any]


class GatewayDenied(Exception):
    """Controlled refusal (policy, classification, kill switch, budget, routing, validation). Fail closed."""

    def __init__(self, code: str, reason: str = "", *, request_id: str = "") -> None:
        super().__init__(f"{code}: {reason}"[:300])
        self.code = code
        self.reason = reason
        self.request_id = request_id
