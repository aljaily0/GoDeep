"""Local budget guard for AI repair calls.

Costs are estimates based on character/token heuristics and caller-supplied rates;
provider billing remains authoritative. No persistent store or secret logging.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

MAX_BUDGET_USD = 100.0
MAX_CALLS = 20


def estimate_tokens(value: Any) -> int:
    """Conservative text estimate (~4 chars/token), with a minimum of one."""
    try:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        text = str(value)
    return max(1, (len(text) + 3) // 4)


@dataclass
class RepairBudget:
    budget_usd: float = 1.0
    max_calls: int = 5
    input_usd_per_million_tokens: float = 0.0
    output_usd_per_million_tokens: float = 0.0
    calls: int = 0
    estimated_cost_usd: float = 0.0
    ledger: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        vals = (self.budget_usd, self.input_usd_per_million_tokens, self.output_usd_per_million_tokens)
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 for v in vals):
            raise ValueError("budget and rates must be non-negative numbers")
        if self.budget_usd > MAX_BUDGET_USD:
            raise ValueError("budget_usd exceeds the hard maximum")
        if isinstance(self.max_calls, bool) or not isinstance(self.max_calls, int) or not 1 <= self.max_calls <= MAX_CALLS:
            raise ValueError("max_calls must be between 1 and 20")

    def can_call(self) -> bool:
        return self.calls < self.max_calls and self.estimated_cost_usd < self.budget_usd

    def record(self, *, input_tokens: int, output_tokens: int, status: str) -> dict[str, Any]:
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in (input_tokens, output_tokens)):
            raise ValueError("token counts must be non-negative integers")
        cost = (input_tokens * self.input_usd_per_million_tokens + output_tokens * self.output_usd_per_million_tokens) / 1_000_000
        self.calls += 1
        self.estimated_cost_usd += cost
        item = {"call": self.calls, "input_tokens_estimated": input_tokens,
                "output_tokens_estimated": output_tokens, "estimated_cost_usd": round(cost, 8),
                "status": str(status)[:40]}
        self.ledger.append(item)
        return item


def budgeted_repair_provider(provider: Callable[..., Mapping[str, Any] | None], budget: RepairBudget):
    """Wrap a provider callback; stop before calling it when budget is exhausted."""
    def wrapped(report: Mapping[str, Any], attempt: int, workspace):
        if not budget.can_call():
            return None
        input_estimate = estimate_tokens(report)
        try:
            result = provider(report, attempt, workspace)
        except Exception:
            budget.record(input_tokens=input_estimate, output_tokens=0, status="provider_error")
            raise
        output_estimate = estimate_tokens(result) if result is not None else 1
        budget.record(input_tokens=input_estimate, output_tokens=output_estimate,
                      status="patch_returned" if result is not None else "no_patch")
        return result
    return wrapped
