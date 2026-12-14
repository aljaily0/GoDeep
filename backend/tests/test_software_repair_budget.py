import pytest
from app.software_repair_budget import RepairBudget, budgeted_repair_provider, estimate_tokens


def test_budget_stops_before_call_limit():
    budget = RepairBudget(budget_usd=1, max_calls=1)
    calls = []
    wrapped = budgeted_repair_provider(lambda *args: calls.append(1) or {"changes": []}, budget)
    assert wrapped({"status": "failed"}, 1, ".") == {"changes": []}
    assert wrapped({"status": "failed"}, 2, ".") is None
    assert len(calls) == 1
    assert budget.calls == 1


def test_cost_estimate_enforces_budget():
    budget = RepairBudget(budget_usd=0.00001, max_calls=5,
                          input_usd_per_million_tokens=10,
                          output_usd_per_million_tokens=10)
    budget.record(input_tokens=1000, output_tokens=1000, status="ok")
    assert budget.estimated_cost_usd == pytest.approx(0.02)
    assert not budget.can_call()


def test_rejects_invalid_budget_and_rates():
    with pytest.raises(ValueError):
        RepairBudget(budget_usd=-1)
    with pytest.raises(ValueError):
        RepairBudget(max_calls=21)


def test_estimate_tokens_is_bounded_minimum():
    assert estimate_tokens("") == 1
    assert estimate_tokens("12345") == 2
