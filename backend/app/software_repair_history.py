"""Aggregate repair-attempt history into reliability and cost indicators.

This module is deliberately storage-agnostic: callers provide records from their
chosen persistence layer. It does not claim persistence or provider billing data.
"""
from __future__ import annotations

import math
from collections import Counter
from typing import Any, Iterable, Mapping

_OUTCOMES = {"improved", "still_passing", "not_fixed", "regressed", "unverified"}


def summarize_repair_history(records: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize repair records without retaining prompts, logs, or secrets.

    Expected fields per record: outcome/status, before_fingerprint,
    after_fingerprint, estimated_cost_usd, and attempt. Unknown/malformed values
    are excluded from rates rather than silently treated as successes.
    """
    rows = [r for r in records if isinstance(r, Mapping)]
    outcomes: Counter[str] = Counter()
    costs: list[float] = []
    before_fingerprints: Counter[str] = Counter()
    after_fingerprints: Counter[str] = Counter()
    duplicate_attempts = 0
    malformed_costs = 0

    for row in rows:
        outcome = row.get("outcome", row.get("status", "unverified"))
        outcome = outcome if outcome in _OUTCOMES else "unverified"
        outcomes[outcome] += 1

        before = row.get("before_fingerprint")
        after = row.get("after_fingerprint")
        if isinstance(before, str) and before:
            before_fingerprints[before] += 1
        if isinstance(after, str) and after:
            after_fingerprints[after] += 1

        cost = row.get("estimated_cost_usd")
        if cost is not None:
            if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost < 0:
                malformed_costs += 1
            else:
                costs.append(float(cost))

    seen_attempts: set[tuple[str, str]] = set()
    for row in rows:
        run_id, attempt = row.get("run_id"), row.get("attempt")
        if isinstance(run_id, str) and run_id and isinstance(attempt, int) and not isinstance(attempt, bool):
            key = (run_id, str(attempt))
            if key in seen_attempts:
                duplicate_attempts += 1
            seen_attempts.add(key)

    verified = sum(outcomes[k] for k in ("improved", "still_passing", "not_fixed", "regressed"))
    positive = outcomes["improved"] + outcomes["still_passing"]
    total = len(rows)
    return {
        "attempts_total": total,
        "outcomes": {key: outcomes[key] for key in sorted(_OUTCOMES)},
        "verified_attempts": verified,
        "positive_outcomes": positive,
        "positive_rate_verified": round(positive / verified, 4) if verified else None,
        "regression_rate_verified": round(outcomes["regressed"] / verified, 4) if verified else None,
        "estimated_cost_usd_total": round(sum(costs), 8),
        "estimated_cost_records_counted": len(costs),
        "estimated_cost_records_invalid": malformed_costs,
        "estimated_cost_per_positive_outcome_usd": round(sum(costs) / positive, 8) if positive else None,
        "repeated_before_fingerprints": sum(n - 1 for n in before_fingerprints.values() if n > 1),
        "repeated_after_fingerprints": sum(n - 1 for n in after_fingerprints.values() if n > 1),
        "duplicate_run_attempt_keys": duplicate_attempts,
        "persistence_provided_by_caller": True,
        "human_review_required": True,
        "promotion_allowed": False,
    }
