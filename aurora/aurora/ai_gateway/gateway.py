"""AURORA AI Gateway: the single policy-governed entry point for model inference (Phase 2).

Every step fails closed. Model output is untrusted data; the gateway never executes proposed tool calls and
returns no authorisation of any kind. Evidence (usage + audit) is recorded for every outcome and carries
metadata only; if evidence cannot be recorded the request fails.
"""
from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterator, Mapping

from aurora.retrieval import Classification, injection_findings

from . import classification as clf
from .contracts import (CAP_STREAMING, CAP_STRUCTURED, CAP_TEXT, CAP_TOOLS, CAPABILITIES, AIRequest, AIResult,
                        CancelToken, ErrorCategory, GatewayDenied, HealthStatus, Message, ModelDescriptor,
                        Principal, ProviderCall, ProviderError, ProviderResult, RoutingDecision, Usage)
from .ports import (BUDGET_KEYS, AuditDecision, AuditSink, BudgetDenied, BudgetLedger, ManifestLookup,
                    PolicyStore, Reservation, TaskResolver, TenantAIPolicy, UsageRecord, UsageSink)
from .egress import (CATEGORIES, EXTERNAL_PURPOSES, PUBLIC_KNOWLEDGE, PUBLIC_SYSTEM_PROMPT, EgressFirewall,
                     sha256_text)
from .health import ProviderHealth, ProviderHealthRegistry
from .purposes import ABSOLUTE_MAX_TIMEOUT, DEFAULT_MAX_TIMEOUT, DEFAULT_PURPOSES, PurposeSpec
from .response_firewall import ResponseFirewall
from .routing import RouteInput, estimate_cost, route
from .validation import SchemaUnsupported, check_schema, validate

GATEWAY_PRINCIPAL = "service:ai-gateway"          # identity used to read provider secrets
MAX_RESPONSE_BYTES = 64 * 1024
MAX_RETRIES = 2
MAX_TOOL_CALLS = 16
MAX_RETRY_DELAY = 10.0
MAX_TIMEOUT = DEFAULT_MAX_TIMEOUT      # general ceiling; a purpose may raise its own up to ABSOLUTE_MAX_TIMEOUT
FALLBACK_CATEGORIES = frozenset({ErrorCategory.UNAVAILABLE, ErrorCategory.RATE_LIMITED,
                                 ErrorCategory.NOT_CONFIGURED})
FAILED_CODES = frozenset({"provider_error", "malformed_model_output", "response_too_large", "internal_error"})
_TOOL_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_\-]{0,63}$")
_ROLES = ("system", "user", "assistant")


_POSSIBLY_BILLED = frozenset({ErrorCategory.TIMEOUT, ErrorCategory.UNAVAILABLE, ErrorCategory.UNKNOWN,
                              ErrorCategory.MALFORMED_RESPONSE, ErrorCategory.CONTENT_FILTER,
                              ErrorCategory.CANCELLED})


def _approx_tokens(msgs: tuple[Message, ...]) -> int:
    return sum(math.ceil(len(m.content) / 4) + 4 for m in msgs) + 8


class _Run:
    """Mutable per-request state used to build evidence and provenance (never stores content for evidence)."""

    def __init__(self, req: AIRequest, now: datetime) -> None:
        self.req = req
        self.started = time.monotonic()
        self.at = now
        self.principal = "unknown"
        self.agent_id: str | None = None
        self.declared = Classification.RESTRICTED
        self.effective = Classification.RESTRICTED
        self.detection: dict = {}
        self.injection: list[str] = []
        self.tools_stripped = False
        self.policy: TenantAIPolicy | None = None
        self.policy_limits: dict[str, float | None] = {}
        self.task_key: str | None = None
        self.messages: tuple[Message, ...] = ()
        self.capabilities: frozenset[str] = frozenset()
        self.max_output = req.max_output_tokens if isinstance(req.max_output_tokens, int) else 0
        self.min_context = 0
        self.output_schema: Mapping[str, Any] | None = None
        self.tools: tuple = ()
        self.prompt: dict | None = None
        self.candidates: list[RoutingDecision] = []
        self.rejected: list[tuple[str, str]] = []
        self.chosen: RoutingDecision | None = None
        self.desc: ModelDescriptor | None = None
        self.redactions: dict[str, int] = {}
        self.attempts = 0
        self.usage_source = "none"
        self.in_tokens: int | None = None
        self.out_tokens: int | None = None
        self.cached_tokens: int | None = None
        self.total_tokens: int | None = None
        self.task_scoped = False
        self.retry_on_timeout = True
        self.cancel: CancelToken | None = None     # caller's cooperative cancellation (infer only)
        self.cost_est: float | None = None
        self.cost_rep: float | None = None
        self.session_charged = False
        self.fallbacks: list[str] = []
        self.reasons: list[str] = []
        self.latency_ms: float | None = None
        self.model_reported: str | None = None
        self.provider_request_id: str | None = None
        self.finish_reason: str | None = None
        self.ext_summary: dict | None = None
        self.egress: dict | None = None            # Egress Firewall evidence (no private text, ever)


@dataclass
class _Cand:
    adapter: Any
    desc: ModelDescriptor
    call: ProviderCall
    key: Any
    res: Reservation
    est_in: int
    est_out: int
    settled: bool = False


class GatewayStream:
    """Iterator of text deltas. ``result`` (AIResult with provenance) is set once the stream is exhausted."""

    def __init__(self, factory: Callable[["GatewayStream"], Iterator[str]]) -> None:
        self.result: AIResult | None = None
        self._it = factory(self)

    def __iter__(self) -> "GatewayStream":
        return self

    def __next__(self) -> str:
        return next(self._it)

    def close(self) -> None:
        self._it.close()


class AIGateway:
    def __init__(self, providers: Mapping[str, Any], *, policy_store: PolicyStore, kill_switch: Any,
                 budget: BudgetLedger, usage_sink: UsageSink, audit_sink: AuditSink, secret_store: Any,
                 prompt_registry: Any = None, manifest_lookup: ManifestLookup | None = None,
                 task_resolver: TaskResolver | None = None, clock: Callable[[], datetime] | None = None,
                 purposes: Mapping[str, PurposeSpec] | None = None,
                 secret_paths: Mapping[str, str] | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 egress_firewall: EgressFirewall | None = None,
                 response_firewall: ResponseFirewall | None = None,
                 health: ProviderHealthRegistry | None = None,
                 model_approved: Callable[[str, str], bool] | None = None) -> None:
        self._providers = dict(providers)
        self._policy_store = policy_store
        self._kill = kill_switch
        self._budget = budget
        self._usage_sink = usage_sink
        self._audit_sink = audit_sink
        self._secrets = secret_store
        self._prompts = prompt_registry
        self._manifest = manifest_lookup
        self._tasks = task_resolver
        if clock is None:
            from aurora.contracts import utc_now
            clock = utc_now
        self._clock = clock
        self._purposes = dict(purposes if purposes is not None else DEFAULT_PURPOSES)
        self._secret_paths = dict(secret_paths or {})
        self._sleep = sleep
        # External Data Egress Firewall. None => NO external dispatch is possible (fail closed).
        self._egress = egress_firewall
        self._resp_fw = response_firewall or ResponseFirewall()
        self._health = health if health is not None else ProviderHealthRegistry()
        # Model activation governance: ``model_approved(provider_id, model_id) -> bool`` supplied by the host (the
        # backend backs it with its model registry). Default None = every configured model is approved (backward
        # compatible); production wiring MUST supply it. A raising callable means "not approved".
        self._model_approved = model_approved

    # ------------------------------------------------------------------ public API
    def describe_providers(self) -> dict[str, tuple[ModelDescriptor, ...]]:
        out: dict[str, tuple[ModelDescriptor, ...]] = {}
        for pid, a in sorted(self._providers.items()):
            try:
                out[pid] = tuple(a.describe())
            except Exception:
                out[pid] = ()
        return out

    def health(self) -> dict[str, HealthStatus]:
        out: dict[str, HealthStatus] = {}
        for pid, a in sorted(self._providers.items()):
            try:
                out[pid] = a.health_check()
            except Exception:
                out[pid] = HealthStatus(False, "health_check_failed")
        return out

    def provider_health(self) -> dict[str, ProviderHealth]:
        """Normalised breaker/operator state (AVAILABLE, DEGRADED, RATE_LIMITED, UNAVAILABLE, DISABLED,
        CONFIGURATION_ERROR) for every registered provider."""
        return {pid: self._health.state(pid) for pid in sorted(self._providers)}

    @property
    def health_registry(self) -> ProviderHealthRegistry:
        return self._health

    def infer(self, req: AIRequest, *, session: Any = None, cancel: CancelToken | None = None) -> AIResult:
        """``cancel``: optional cooperative cancellation. When set before/while the provider call runs, the dispatch stops
        (no retry, no fallback), the adapter is asked to abandon the in-flight request and a late provider result is
        never returned: the call raises ``GatewayDenied(provider_error, cancelled)``."""
        run = _Run(req, self._clock())
        run.cancel = cancel
        try:
            self._prepare(run, streaming=False)
            pr, _cand = self._dispatch(run, session)
            result = self._finalize(run, pr)
        except GatewayDenied as d:
            raise self._evidence_fail(run, d) from None
        except Exception:
            raise self._evidence_fail(run, GatewayDenied("internal_error", "unexpected_error")) from None
        self._evidence_ok(run)
        return result

    def stream(self, req: AIRequest, *, session: Any = None) -> GatewayStream:
        run = _Run(req, self._clock())
        try:
            self._prepare(run, streaming=True)
        except GatewayDenied as d:
            raise self._evidence_fail(run, d) from None
        except Exception:
            raise self._evidence_fail(run, GatewayDenied("internal_error", "unexpected_error")) from None
        return GatewayStream(lambda s: self._stream_gen(s, run, session))

    # ------------------------------------------------------------------ evidence
    def _deny(self, run: _Run, code: str, reason: str = "") -> GatewayDenied:
        return GatewayDenied(code, reason, request_id=run.req.request_id)

    def _evidence_fail(self, run: _Run, d: GatewayDenied) -> GatewayDenied:
        d.request_id = run.req.request_id
        outcome = "failed" if d.code in FAILED_CODES else "denied"
        try:
            self._emit(run, outcome, d.code, d.reason)
        except Exception:
            return GatewayDenied("evidence_unavailable", "evidence could not be recorded",
                                 request_id=run.req.request_id)
        return d

    def _evidence_ok(self, run: _Run) -> None:
        try:
            self._emit(run, "allowed", "ok", "")
        except Exception:
            raise GatewayDenied("evidence_unavailable", "evidence could not be recorded",
                                request_id=run.req.request_id) from None

    def _best_effort_evidence(self, run: _Run, outcome: str, code: str, reason: str) -> None:
        try:
            self._emit(run, outcome, code, reason)
        except Exception:
            pass

    def _emit(self, run: _Run, outcome: str, code: str, reason: str) -> None:
        r = run.req
        if run.latency_ms is None:
            run.latency_ms = (time.monotonic() - run.started) * 1000
        cur = run.desc.pricing.currency if run.desc else None
        prov = run.chosen.provider_id if run.chosen else None
        model = run.chosen.model_id if run.chosen else None
        self._usage_sink.record(UsageRecord(
            request_id=r.request_id, tenant_id=str(r.tenant_id), task_id=r.task_id, execution_id=r.execution_id,
            agent_id=run.agent_id, principal=run.principal, purpose=str(r.purpose), outcome=outcome, code=code,
            provider=prov, model=model, input_tokens=run.in_tokens, output_tokens=run.out_tokens,
            usage_source=run.usage_source, cost_estimated=run.cost_est, cost_reported=run.cost_rep,
            currency=cur, latency_ms=run.latency_ms, attempts=run.attempts, trace_id=r.trace_id, at=run.at,
            cached_input_tokens=run.cached_tokens, total_tokens=run.total_tokens,
            classification_declared=run.declared.name, classification_effective=run.effective.name,
            location=run.chosen.location if run.chosen else None))
        self._audit_sink.record(AuditDecision(
            request_id=r.request_id, tenant_id=str(r.tenant_id), principal=run.principal, purpose=str(r.purpose),
            outcome=outcome, code=code, reason=reason[:200],
            declared_classification=run.declared.name, effective_classification=run.effective.name,
            provider=prov, model=model, location=run.chosen.location if run.chosen else None,
            prompt=dict(run.prompt or {}), redactions=dict(run.redactions),
            injection_flagged=bool(run.injection), routing_reasons=tuple(run.reasons),
            task_id=r.task_id, execution_id=r.execution_id, agent_id=run.agent_id, trace_id=r.trace_id,
            at=run.at, egress=self._egress_evidence(run, outcome, code)))

    def _egress_evidence(self, run: _Run, outcome: str, code: str) -> dict | None:
        if run.egress is not None:
            return dict(run.egress, at=run.at.isoformat())
        r = run.req
        if r.purpose != PUBLIC_KNOWLEDGE:
            return None
        text = r.messages[0].content if isinstance(r.messages, tuple) and r.messages and isinstance(
            r.messages[0], Message) and isinstance(r.messages[0].content, str) else ""
        return {"decision": "not_external" if run.chosen is not None and run.chosen.location == "local"
                else "denied_before_evaluation", "category": r.egress_category if r.egress_category in CATEGORIES else None,
                "normalized_query": None, "query_sha256": sha256_text(text), "query_chars": len(text),
                "reasons": [code], "detections": [], "policy_version": None, "provider":
                run.chosen.provider_id if run.chosen else None, "host": None, "at": run.at.isoformat()}

    # ------------------------------------------------------------------ kill switch
    def _kill_check(self, run: _Run) -> None:
        try:
            active = bool(self._kill.is_global()) or bool(self._kill.is_tenant(run.req.tenant_id))
        except Exception:
            raise self._deny(run, "kill_switch_unavailable", "emergency stop state unreadable") from None
        if active:
            raise self._deny(run, "kill_switch_active", "emergency stop is active")

    # ------------------------------------------------------------------ pipeline steps 1-9
    def _prepare(self, run: _Run, *, streaming: bool) -> None:
        req = run.req
        p = req.principal
        if not isinstance(p, Principal) or p.kind not in ("user", "agent", "service") \
                or not isinstance(p.id, str) or not p.id:
            raise self._deny(run, "principal_invalid")
        run.principal = p.ref
        if not isinstance(req.tenant_id, str) or not req.tenant_id or p.tenant_id != req.tenant_id:
            raise self._deny(run, "tenant_mismatch", "principal tenant differs from request tenant")
        self._validate_shape(run)
        self._kill_check(run)
        try:
            self._prepare_policy(run, streaming)
        except GatewayDenied:
            raise
        except Exception:
            raise self._deny(run, "policy_evaluation_failed", "policy evaluation raised") from None

    def _validate_shape(self, run: _Run) -> None:
        req = run.req
        if not isinstance(req.messages, tuple) or not req.messages or any(
                not isinstance(m, Message) or m.role not in _ROLES or not isinstance(m.content, str)
                for m in req.messages):
            raise self._deny(run, "request_invalid", "messages")
        mo = req.max_output_tokens
        if not isinstance(mo, int) or isinstance(mo, bool) or mo <= 0:
            raise self._deny(run, "request_invalid", "max_output_tokens")
        t = req.timeout_seconds
        if not isinstance(t, (int, float)) or isinstance(t, bool) or not (0 < t <= ABSOLUTE_MAX_TIMEOUT):
            raise self._deny(run, "request_invalid", "timeout_seconds")
        if req.temperature is not None and (not isinstance(req.temperature, (int, float))
                                            or not (0 <= req.temperature <= 2)):
            raise self._deny(run, "request_invalid", "temperature")
        if not isinstance(req.required_capabilities, (set, frozenset)) or not \
                set(req.required_capabilities) <= CAPABILITIES:
            raise self._deny(run, "capability_not_permitted", "unknown capability")

    def _prepare_policy(self, run: _Run, streaming: bool) -> None:
        req = run.req
        # 2 tenant / task: the budget key comes from the resolver, never from the caller
        if req.task_id is not None:
            key = self._tasks.resolve(req.tenant_id, req.task_id) if self._tasks is not None else None
            if not key:
                raise self._deny(run, "task_not_in_tenant")
            run.task_key = key
        # 3 agent identity
        floors: list[Classification] = []
        features: set[str] = set()
        if req.principal.kind == "agent":
            aid = req.agent_id
            if not aid or aid != req.principal.id or "@" not in aid:
                raise self._deny(run, "agent_identity_invalid")
            run.agent_id = aid
            name, _, version = aid.partition("@")
            manifest = self._manifest(name, version) if self._manifest else None
            if manifest is None:
                raise self._deny(run, "agent_not_active")
            floors.append(clf.coerce(manifest.security_policy.data_classification))
            features = set(manifest.model_requirements.required_features)
            run.min_context = int(manifest.model_requirements.min_context_tokens or 0)
            if not features <= CAPABILITIES:
                raise self._deny(run, "agent_requirement_unsatisfiable", "unknown required feature")
        elif req.agent_id is not None:
            raise self._deny(run, "agent_identity_invalid", "agent_id on non-agent principal")
        # 4 purpose and capabilities
        spec = self._purposes.get(req.purpose) if isinstance(req.purpose, str) else None
        if spec is None:
            raise self._deny(run, "purpose_not_registered")
        run.task_scoped = bool(getattr(spec, "task_scoped", False))
        # per-purpose timeout ceiling (300 s unless the purpose is an approved heavy one, never above 600 s)
        ceiling = min(float(getattr(spec, "max_timeout_seconds", MAX_TIMEOUT)), ABSOLUTE_MAX_TIMEOUT)
        if req.timeout_seconds > ceiling:
            raise self._deny(run, "request_invalid", "timeout_seconds")
        run.retry_on_timeout = bool(getattr(spec, "retry_on_timeout", True))
        messages = req.messages
        if req.purpose == PUBLIC_KNOWLEDGE:
            # exactly ONE caller message (the canonical public query), no tools, no prompt registry text, no history;
            # the system prompt is the gateway's own fixed one.
            bad = None
            if len(messages) != 1 or messages[0].role != "user":
                bad = "single_user_message_required"
            elif req.tools:
                bad = "tools_not_allowed"
            elif req.prompt_name is not None:
                bad = "prompt_registry_not_allowed"
            elif req.egress_category not in CATEGORIES:
                bad = "egress_category_invalid"
            if bad:
                run.egress = {"decision": "denied", "category": req.egress_category if req.egress_category in CATEGORIES
                              else None, "normalized_query": None, "query_sha256": sha256_text(
                                  messages[0].content if messages and isinstance(messages[0].content, str) else ""),
                              "query_chars": len(messages[0].content) if messages else 0, "reasons": [bad],
                              "detections": [], "policy_version": None, "provider": None, "host": None}
                raise self._deny(run, "egress_denied", bad)
            messages = (Message("system", PUBLIC_SYSTEM_PROMPT, True),) + tuple(messages)
        elif req.egress_category is not None:
            raise self._deny(run, "request_invalid", "egress_category")
        schema = req.output_schema
        run.tools = tuple(req.tools)
        if req.prompt_name is not None:
            pv = self._prompts.get_approved(req.prompt_name, req.prompt_version) if self._prompts else None
            if pv is None:
                raise self._deny(run, "prompt_not_approved")
            if pv.agent_id and pv.agent_id != req.agent_id:
                raise self._deny(run, "prompt_not_approved", "prompt bound to another agent")
            floors.append(clf.coerce(pv.classification_floor))
            features |= set(pv.model_requirements)
            if pv.output_schema is not None:
                if schema is not None and dict(schema) != dict(pv.output_schema):
                    raise self._deny(run, "schema_conflict")
                schema = pv.output_schema
            messages = (Message("system", pv.text, True),) + tuple(messages)
            run.prompt = {"name": pv.name, "version": pv.version, "digest": pv.digest}
        run.messages = messages
        run.output_schema = schema
        caps = set(req.required_capabilities) | {CAP_TEXT} | features
        if schema is not None:
            caps.add(CAP_STRUCTURED)
        if run.tools:
            caps.add(CAP_TOOLS)
        if streaming:
            caps.add(CAP_STREAMING)
            if run.tools:
                raise self._deny(run, "capability_not_permitted", "tools cannot be streamed")
        if not caps <= CAPABILITIES or not caps <= spec.allowed_capabilities:
            raise self._deny(run, "capability_not_permitted", "capability not allowed for purpose")
        try:
            if schema is not None:
                check_schema(schema)
            names = [t.name for t in run.tools]
            if len(set(names)) != len(names) or any(not _TOOL_NAME.match(n) for n in names):
                raise SchemaUnsupported("tool names")
            for t in run.tools:
                check_schema(t.parameters)
        except SchemaUnsupported:
            raise self._deny(run, "unsupported_schema") from None
        run.max_output = min(req.max_output_tokens, spec.max_output_tokens)
        # 5 classification (declared, floors and detection; redaction later never lowers it)
        run.declared = clf.coerce(req.declared_classification)
        run.effective, run.detection = clf.effective(req.declared_classification, floors=floors,
                                                     texts=[m.content for m in messages])
        policy = self._policy_store.get(req.tenant_id)
        run.policy = policy
        run.policy_limits = {k: (policy.limit(k) if policy else None) for k in BUDGET_KEYS}
        # 6 prompt security (only messages labelled untrusted are screened)
        findings: list[str] = []
        for m in req.messages:
            if not m.trusted:
                findings.extend(injection_findings(m.content))
        if findings:
            run.injection = findings
            if run.tools:
                run.tools = ()
                run.tools_stripped = True
                caps.discard(CAP_TOOLS)
            if policy is None or policy.block_on_injection:
                raise self._deny(run, "prompt_injection_detected")
        run.capabilities = frozenset(caps)
        # A task-scoped purpose must name a (resolved, same-tenant) task, so task budgets cannot be bypassed by omitting
        # it. Non-task purposes carry no task: task limits do not apply to them, tenant limits always do.
        if run.task_scoped and run.task_key is None:
            raise self._deny(run, "task_required", "this purpose is task-scoped but no task was given")
        # 7-9 tenant policy, provider policy and routing
        cost_limited = run.policy_limits["tenant_monthly_cost"] is not None or (
            run.task_key is not None and run.policy_limits["task_cost"] is not None)
        cands, rejected = route(self._providers, RouteInput(
            capabilities=run.capabilities, classification=run.effective, purpose=req.purpose, policy=policy,
            approx_input_tokens=_approx_tokens(messages), max_output_tokens=run.max_output,
            min_context=run.min_context, quality_tier=req.quality_tier, cost_limited=cost_limited,
            egress_ready=self._egress is not None and bool(self._egress.policy.enabled),
            egress_providers=frozenset(self._egress.policy.allowed_providers) if self._egress is not None
            else frozenset(),
            model_approved=self._model_approved, provider_available=self._health.would_allow))
        run.rejected = list(rejected)
        run.reasons = [f"class={run.effective.name}", f"candidates={len(cands)}"] + \
                      [f"rejected:{n}:{why}" for n, why in rejected][:20]
        if not cands:
            if rejected and all(w == "cost_unverifiable" for _, w in rejected):
                raise self._deny(run, "cost_unverifiable", "no priced model for a cost-limited budget")
            raise self._deny(run, "no_authorized_provider", "no provider is authorised for this request")
        run.candidates = cands

    # ------------------------------------------------------------------ dispatch helpers
    def _api_key(self, desc: ModelDescriptor) -> Any:
        path = self._secret_paths.get(desc.provider_id)
        if desc.location == "local" and path is None:
            return None
        path = path or f"ai/providers/{desc.provider_id}/api_key"
        return self._secrets.get(path, principal=GATEWAY_PRINCIPAL)

    def _build_call(self, run: _Run, desc: ModelDescriptor) -> ProviderCall:
        redact = desc.location == "external" and run.policy is not None and run.policy.redact_pii_external
        msgs: list[Message] = []
        counts: dict[str, int] = {}
        for m in run.messages:
            text = m.content
            if redact:
                text, c = clf.redact(text)
                for k, v in c.items():
                    counts[k] = counts.get(k, 0) + v
            msgs.append(Message(m.role, text, m.trusted))
        run.redactions = counts
        req = run.req
        return ProviderCall(request_id=req.request_id, model_id=desc.model_id, messages=tuple(msgs),
                            max_output_tokens=run.max_output, timeout_seconds=float(req.timeout_seconds),
                            temperature=req.temperature, output_schema=run.output_schema,
                            output_schema_name=req.output_schema_name, tools=run.tools,
                            correlation_id=req.request_id if desc.location == "external"
                            else (req.trace_id or req.request_id))

    def _egress_gate(self, run: _Run, desc: ModelDescriptor, adapter: Any, call: ProviderCall) -> None:
        """Kernel egress rule, evaluated on the EXACT outbound call right before it is dispatched. Runs for every
        candidate, every fallback and every retry, so no caller/agent/provider choice can bypass it."""
        if desc.location != "external":
            return
        host = getattr(adapter, "host", None)
        host = host if isinstance(host, str) else None
        if run.req.purpose not in EXTERNAL_PURPOSES or self._egress is None or not self._egress.policy.enabled:
            run.egress = {"decision": "denied", "category": None, "normalized_query": None, "query_sha256": "",
                          "query_chars": 0, "reasons": ["kernel_local_only_purpose" if run.req.purpose
                                                        not in EXTERNAL_PURPOSES else "egress_firewall_unavailable"],
                          "detections": [], "policy_version": None, "provider": desc.provider_id, "host": host}
            raise self._deny(run, "egress_denied", run.egress["reasons"][0])
        try:
            decision = self._egress.evaluate_call(call, category=run.req.egress_category,
                                                  declared_classification=run.effective,
                                                  provider_id=desc.provider_id, tenant_id=run.req.tenant_id)
        except Exception:
            raise self._deny(run, "egress_denied", "firewall_error") from None
        run.egress = decision.audit(provider=desc.provider_id, host=host)
        if not decision.allowed:
            raise self._deny(run, "egress_denied", ",".join(decision.reasons)[:180])

    def _open(self, run: _Run, rd: RoutingDecision, session: Any) -> _Cand | None:
        """Kill check, secret, redacted call, budget reservation, session charge. None = skip candidate."""
        self._kill_check(run)
        adapter = self._providers[rd.provider_id]
        desc = next(d for d in adapter.describe() if d.model_id == rd.model_id)
        name = f"{rd.provider_id}/{rd.model_id}"
        try:
            key = self._api_key(desc)
        except Exception:
            run.rejected.append((name, "not_configured"))
            run.fallbacks.append(f"{name}:not_configured")
            return None
        call = self._build_call(run, desc)
        self._egress_gate(run, desc, adapter, call)
        try:
            est = adapter.estimate_usage(call)
            est_in, est_out = int(est.input_tokens), int(est.max_output_tokens)
        except Exception:
            est_in, est_out = 0, run.max_output
        est_in = max(est_in, _approx_tokens(call.messages))
        est_out = min(max(est_out, 0), run.max_output) or run.max_output
        cost = estimate_cost(desc, est_in, est_out)
        try:
            res = self._budget.reserve(tenant_id=run.req.tenant_id, task_key=run.task_key,
                                       period=self._clock().strftime("%Y-%m"), tokens=est_in + est_out,
                                       cost=cost, limits=run.policy_limits)
        except BudgetDenied as e:
            raise self._deny(run, e.code, "budget check refused the request") from None
        cand = _Cand(adapter, desc, call, key, res, est_in, est_out)
        if session is not None and not run.session_charged:
            try:
                session.step(cost or 0.0)
            except Exception:
                self._budget.release(res)
                raise self._deny(run, "session_budget_exceeded", "execution session limits") from None
            run.session_charged = True
        run.chosen = rd
        run.desc = desc
        run.cost_est = cost
        return cand

    def _settle(self, run: _Run, c: _Cand, usage: Usage | None) -> None:
        if c.settled:
            return
        known = usage is not None and (usage.total_tokens is not None or (
            usage.input_tokens is not None and usage.output_tokens is not None))
        if known:
            i, o = usage.input_tokens, usage.output_tokens
            tokens = usage.total_tokens if usage.total_tokens is not None else (i or 0) + (o or 0)
            cost = estimate_cost(c.desc, i, o) if (i is not None and o is not None) else None
            run.usage_source, run.in_tokens, run.out_tokens = "provider", i, o
            run.cached_tokens, run.total_tokens = usage.cached_input_tokens, tokens
            run.cost_rep = usage.reported_cost
        else:                                            # unknown usage: charge the reservation (estimate)
            tokens, cost = c.res.tokens, c.res.cost
            run.usage_source, run.in_tokens, run.out_tokens = "estimate", c.est_in, c.est_out
        charge = cost if cost is not None else c.res.cost
        run.cost_est = charge
        c.settled = True
        self._budget.settle(c.res, tokens=int(tokens), cost=charge)

    def _release(self, c: _Cand) -> None:
        if not c.settled:
            c.settled = True
            self._budget.release(c.res)

    def _delay(self, err: ProviderError, attempt: int) -> float:
        ra = err.retry_after
        d = ra if isinstance(ra, (int, float)) and math.isfinite(ra) else 0.2 * (2 ** attempt)
        return max(0.0, min(float(d), MAX_RETRY_DELAY))

    def _call(self, run: _Run, c: _Cand) -> ProviderResult:
        cancel = run.cancel if run.cancel is not None else CancelToken()
        structured = c.call.output_schema is not None
        for attempt in range(MAX_RETRIES + 1):
            if cancel.cancelled:
                raise ProviderError(ErrorCategory.CANCELLED, cancel.reason or "cancelled")
            self._kill_check(run)                      # immediately before every dispatch / retry
            self._egress_gate(run, c.desc, c.adapter, c.call)   # again on the exact call, for every attempt
            run.attempts += 1
            try:
                fn = c.adapter.generate_structured if structured else c.adapter.generate
                res = fn(c.call, api_key=c.key, cancel=cancel)
                if cancel.cancelled:                   # a late result after cancellation is discarded, never applied
                    raise ProviderError(ErrorCategory.CANCELLED, cancel.reason or "cancelled")
                self._health.record_success(c.desc.provider_id)
                return res
            except ProviderError as e:
                err = e
            except Exception as e:
                err = ProviderError(ErrorCategory.UNKNOWN, type(e).__name__)
            if cancel.cancelled and err.category != ErrorCategory.CANCELLED:   # the abandoned request failed because we closed it
                err = ProviderError(ErrorCategory.CANCELLED, cancel.reason or "cancelled")
            if err.category != ErrorCategory.CANCELLED:
                self._health.record_failure(c.desc.provider_id, err.category, err.retry_after)
            else:
                self._health.release_probe(c.desc.provider_id)
            if not err.retryable or attempt >= MAX_RETRIES or (
                    err.category == ErrorCategory.TIMEOUT and not run.retry_on_timeout):
                raise err
            self._sleep(self._delay(err, attempt))
        raise ProviderError(ErrorCategory.UNKNOWN, "retry loop")   # pragma: no cover

    def _dispatch(self, run: _Run, session: Any) -> tuple[ProviderResult, _Cand]:
        last: ProviderError | None = None
        for rd in run.candidates:
            c = self._open(run, rd, session)
            if c is None:
                continue
            if not self._health.acquire(rd.provider_id):
                self._release(c)
                run.fallbacks.append(f"{rd.provider_id}/{rd.model_id}:circuit_open")
                continue
            try:
                pr = self._call(run, c)
            except ProviderError as e:
                # The provider may have processed (and billed) an ambiguous failure: charge the estimate instead of
                # releasing it, so metered spend never under-counts. Only failures that certainly did not reach the
                # model (not configured, auth, bad request, rate limited) release the reservation.
                if e.category in _POSSIBLY_BILLED:
                    try:
                        self._settle(run, c, None)
                    except Exception:
                        self._release(c)
                else:
                    self._release(c)
                last = e
                run.reasons.append(f"provider_error:{rd.provider_id}/{rd.model_id}:{e.category.value}")
                if e.category in FALLBACK_CATEGORIES:
                    run.fallbacks.append(f"{rd.provider_id}/{rd.model_id}:{e.category.value}")
                    continue
                raise self._deny(run, "provider_error", e.category.value) from None
            except BaseException:
                self._health.release_probe(rd.provider_id)
                self._release(c)
                raise
            run.latency_ms = (time.monotonic() - run.started) * 1000
            self._settle(run, c, pr.usage)
            run.model_reported, run.provider_request_id = pr.model_id, pr.provider_request_id
            run.finish_reason = pr.finish_reason
            return pr, c
        if last is not None:
            raise self._deny(run, "provider_error", last.category.value)
        raise self._deny(run, "provider_not_configured", "no authorised provider is configured")

    # ------------------------------------------------------------------ step 14 + provenance
    def _finalize(self, run: _Run, pr: ProviderResult) -> AIResult:
        text = pr.text if isinstance(pr.text, str) else ""
        if len(text.encode("utf-8", "ignore")) > MAX_RESPONSE_BYTES:
            raise self._deny(run, "response_too_large")
        structured: Any = None
        if run.output_schema is not None:
            def _bad(c: str) -> None:
                raise ValueError(c)
            try:
                structured = json.loads(text, parse_constant=_bad)
            except (ValueError, RecursionError):
                raise self._deny(run, "malformed_model_output", "not valid JSON") from None
            if validate(run.output_schema, structured):
                raise self._deny(run, "malformed_model_output", "schema violation")
        external = run.desc is not None and run.desc.location == "external"
        ext_summary: dict[str, Any] | None = None
        if external:
            ext = self._resp_fw.inspect(text, output_schema=run.output_schema)
            ext_summary = ext.summary()
            if ext.blocked:
                run.reasons.append("external_response_rejected:" + ",".join(ext.block_reasons))
                raise self._deny(run, "external_response_rejected", ",".join(ext.block_reasons)[:180])
            if pr.tool_calls:
                raise self._deny(run, "external_response_rejected", "tool_calls_from_external_provider")
        run.ext_summary = ext_summary
        calls = tuple(pr.tool_calls or ())
        if len(calls) > MAX_TOOL_CALLS:
            raise self._deny(run, "malformed_model_output", "too many tool calls")
        tools = {t.name: t for t in run.tools}
        for tc in calls:
            spec = tools.get(tc.name)
            if spec is None:
                raise self._deny(run, "malformed_model_output", "unknown tool")
            try:
                args = json.loads(tc.arguments_json)
            except (ValueError, TypeError, RecursionError):
                raise self._deny(run, "malformed_model_output", "tool arguments not JSON") from None
            if validate(spec.parameters, args):
                raise self._deny(run, "malformed_model_output", "tool arguments violate schema")
        return AIResult(run.req.request_id, text, structured, calls, self._provenance(run))

    def _provenance(self, run: _Run) -> dict[str, Any]:
        r, d = run.req, run.desc
        return {
            "request_id": r.request_id, "provider": d.provider_id if d else None,
            "model": d.model_id if d else None, "model_reported": run.model_reported,
            "model_version": d.model_version if d else None, "location": d.location if d else None,
            "provider_request_id": run.provider_request_id, "finish_reason": run.finish_reason,
            "prompt": dict(run.prompt) if run.prompt else None,
            "classification": {"declared": run.declared.name, "effective": run.effective.name,
                               "detected_secret_like": bool(run.detection.get("secret_like")),
                               "detected_pii": dict(run.detection.get("pii", {}))},
            "transmission": {"location": d.location if d else None, "pii_redacted": bool(run.redactions),
                             "redaction_counts": dict(run.redactions)},
            "redaction_counts": dict(run.redactions),
            "injection": {"flagged": bool(run.injection), "findings": len(run.injection),
                          "tools_stripped": run.tools_stripped},
            "routing": {"reasons": list(run.reasons), "rejected": [list(x) for x in run.rejected],
                        "fallbacks": list(run.fallbacks)},
            "usage": {"input_tokens": run.in_tokens, "output_tokens": run.out_tokens,
                      "cached_input_tokens": run.cached_tokens, "total_tokens": run.total_tokens,
                      "source": run.usage_source},
            "usage_source": run.usage_source, "cost_estimated": run.cost_est, "cost_reported": run.cost_rep,
            "currency": d.pricing.currency if d else None, "latency_ms": run.latency_ms,
            "attempts": run.attempts, "trace_id": r.trace_id, "task_id": r.task_id,
            "execution_id": r.execution_id, "agent_id": run.agent_id, "purpose": r.purpose,
            "untrusted_external": bool(d and d.location == "external"),
            "external_response": getattr(run, "ext_summary", None),
            "egress": dict(run.egress) if run.egress else None,
        }

    # ------------------------------------------------------------------ streaming
    def _stream_gen(self, stream: GatewayStream, run: _Run, session: Any) -> Iterator[str]:
        c: _Cand | None = None
        cancel = CancelToken()
        yielded = False
        buf: list[str] = []
        size = 0
        usage: Usage | None = None
        last_err: ProviderError | None = None
        try:
            for rd in run.candidates:
                c = self._open(run, rd, session)
                if c is None:
                    continue
                if not self._health.acquire(rd.provider_id):
                    self._release(c)
                    run.fallbacks.append(f"{rd.provider_id}/{rd.model_id}:circuit_open")
                    c = None
                    continue
                err: ProviderError | None = None
                for attempt in range(MAX_RETRIES + 1):
                    self._kill_check(run)
                    self._egress_gate(run, c.desc, c.adapter, c.call)
                    run.attempts += 1
                    it: Any = None
                    try:
                        it = iter(c.adapter.stream(c.call, api_key=c.key, cancel=cancel))
                        for chunk in it:
                            try:
                                self._kill_check(run)          # between chunks
                            except GatewayDenied:
                                cancel.cancel("kill_switch_active")
                                raise
                            if chunk.usage is not None:
                                usage = chunk.usage
                            if chunk.model_id:
                                run.model_reported = chunk.model_id
                            if chunk.provider_request_id:
                                run.provider_request_id = chunk.provider_request_id
                            if chunk.finish_reason:
                                run.finish_reason = chunk.finish_reason
                            if chunk.text_delta:
                                size += len(chunk.text_delta.encode("utf-8", "ignore"))
                                if size > MAX_RESPONSE_BYTES:
                                    cancel.cancel("response_too_large")
                                    raise self._deny(run, "response_too_large")
                                buf.append(chunk.text_delta)
                                yielded = True
                                yield chunk.text_delta
                            if chunk.done:
                                break
                        err = None
                        self._health.record_success(rd.provider_id)
                        break
                    except ProviderError as e:
                        err = e
                        self._health.record_failure(rd.provider_id, e.category, e.retry_after)
                    except (GatewayDenied, GeneratorExit):
                        raise
                    except Exception as e:
                        err = ProviderError(ErrorCategory.UNKNOWN, type(e).__name__)
                    finally:
                        close = getattr(it, "close", None)
                        if callable(close):
                            try:
                                close()
                            except Exception:
                                pass
                    if yielded or not err.retryable or attempt >= MAX_RETRIES:
                        break
                    self._sleep(self._delay(err, attempt))
                if err is None:
                    break
                last_err = err
                run.reasons.append(f"provider_error:{rd.provider_id}/{rd.model_id}:{err.category.value}")
                if yielded:
                    self._settle(run, c, usage)
                    raise self._deny(run, "provider_error", err.category.value)
                self._release(c)
                if err.category in FALLBACK_CATEGORIES:
                    run.fallbacks.append(f"{rd.provider_id}/{rd.model_id}:{err.category.value}")
                    c = None
                    continue
                raise self._deny(run, "provider_error", err.category.value)
            if c is None or c.settled:
                if last_err is not None:
                    raise self._deny(run, "provider_error", last_err.category.value)
                raise self._deny(run, "provider_not_configured", "no authorised provider is configured")
            run.latency_ms = (time.monotonic() - run.started) * 1000
            self._settle(run, c, usage)
            stream.result = self._finalize(run, ProviderResult(
                text="".join(buf), usage=usage or Usage(), model_id=run.model_reported,
                provider_request_id=run.provider_request_id, finish_reason=run.finish_reason))
        except GeneratorExit:
            cancel.cancel("consumer_closed")
            if c is not None:
                self._health.release_probe(c.desc.provider_id)
                self._settle(run, c, usage)
            self._best_effort_evidence(run, "denied", "cancelled", "consumer closed the stream")
            raise
        except GatewayDenied as d:
            if c is not None:
                self._health.release_probe(c.desc.provider_id)
                self._settle(run, c, usage) if yielded else self._release(c)
            raise self._evidence_fail(run, d) from None
        except Exception:
            if c is not None:
                self._health.release_probe(c.desc.provider_id)
                self._settle(run, c, usage) if yielded else self._release(c)
            raise self._evidence_fail(run, GatewayDenied("internal_error", "unexpected_error")) from None
        self._evidence_ok(run)
