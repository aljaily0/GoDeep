"""Deterministic provider/model routing with recorded reasons. Pure: no I/O besides adapter describe/health calls."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

from aurora.retrieval import Classification

from .contracts import ModelDescriptor, RoutingDecision
from .ports import TenantAIPolicy

_TRAINING_YES = {"yes", "true", "enabled", "opt_out_required"}


def estimate_cost(desc: ModelDescriptor, input_tokens: int, output_tokens: int) -> float | None:
    p = desc.pricing
    if p.input_per_mtok is None or p.output_per_mtok is None:
        return None
    return (input_tokens * p.input_per_mtok + output_tokens * p.output_per_mtok) / 1_000_000


def external_allowed(policy: TenantAIPolicy | None, cls: Classification, purpose: str) -> tuple[bool, str]:
    """Routing table. RESTRICTED is never external. No policy => denied."""
    if policy is None:
        return False, "no_tenant_policy"
    if not policy.external_enabled:
        return False, "external_disabled"
    if cls >= Classification.RESTRICTED:
        return False, "restricted_never_external"
    if purpose not in policy.allowed_purposes:
        return False, "purpose_not_allowed_externally"
    if cls > Classification.PUBLIC and cls > min(policy.max_external_classification, Classification.CONFIDENTIAL):
        return False, "classification_above_external_ceiling"
    return True, "ok"


@dataclass(frozen=True)
class RouteInput:
    capabilities: frozenset[str]
    classification: Classification
    purpose: str
    policy: TenantAIPolicy | None
    approx_input_tokens: int
    max_output_tokens: int
    min_context: int
    quality_tier: str
    cost_limited: bool


def route(adapters: Mapping[str, Any], ri: RouteInput) -> tuple[list[RoutingDecision], list[tuple[str, str]]]:
    rejected: list[tuple[str, str]] = []
    ok: list[tuple[tuple, ModelDescriptor, tuple[str, ...]]] = []
    ext_ok, ext_why = external_allowed(ri.policy, ri.classification, ri.purpose)
    for pid in sorted(adapters):
        adapter = adapters[pid]
        try:
            descs = tuple(adapter.describe())
        except Exception:
            rejected.append((pid, "describe_failed"))
            continue
        healthy: bool | None = None
        for d in sorted(descs, key=lambda x: x.model_id):
            name = f"{d.provider_id}/{d.model_id}"
            if d.provider_id != pid:
                rejected.append((name, "provider_id_mismatch"))
                continue
            if d.location == "external":
                if not ext_ok:
                    rejected.append((name, f"external_denied:{ext_why}"))
                    continue
                if pid not in (ri.policy.allowed_providers if ri.policy else ()):
                    rejected.append((name, "provider_not_allowed_by_policy"))
                    continue
                if str(d.data_handling.get("training_use", "")).lower() in _TRAINING_YES:
                    rejected.append((name, "data_handling_unacceptable"))
                    continue
            elif d.location != "local":
                rejected.append((name, "unknown_location"))
                continue
            missing = ri.capabilities - d.capabilities
            if missing:
                rejected.append((name, "missing_capability:" + ",".join(sorted(missing))))
                continue
            if d.context_window is not None and d.context_window < max(
                    ri.min_context, ri.approx_input_tokens + ri.max_output_tokens):
                rejected.append((name, "context_too_small"))
                continue
            if d.max_output_tokens is not None and d.max_output_tokens < ri.max_output_tokens:
                rejected.append((name, "max_output_too_small"))
                continue
            cost = estimate_cost(d, ri.approx_input_tokens, ri.max_output_tokens)
            if ri.cost_limited and cost is None:
                rejected.append((name, "cost_unverifiable"))
                continue
            if healthy is None:
                try:
                    healthy = bool(adapter.health_check().available)
                except Exception:
                    healthy = False
            if not healthy:
                rejected.append((name, "provider_unhealthy"))
                continue
            loc_rank = 0 if (d.location == "local" or ri.classification < Classification.CONFIDENTIAL) else 1
            tier_rank = 0 if d.quality_tier == ri.quality_tier else 1
            key = (loc_rank, tier_rank, math.inf if cost is None else cost, d.provider_id, d.model_id)
            reasons = ("capabilities_ok", f"location={d.location}", f"tier_match={tier_rank == 0}",
                       f"est_cost={'unknown' if cost is None else round(cost, 6)}")
            ok.append((key, d, reasons))
    ok.sort(key=lambda x: x[0])
    rej = tuple(rejected)
    return [RoutingDecision(d.provider_id, d.model_id, d.location, reasons, rej) for _, d, reasons in ok], rejected
