from app.software_repair_history import summarize_repair_history


def test_history_summary_rates_costs_and_repeated_fingerprints():
    result = summarize_repair_history([
        {"run_id": "r1", "attempt": 1, "outcome": "improved", "before_fingerprint": "bad", "after_fingerprint": "good", "estimated_cost_usd": 0.2},
        {"run_id": "r1", "attempt": 2, "outcome": "not_fixed", "before_fingerprint": "bad", "after_fingerprint": "bad", "estimated_cost_usd": 0.1},
        {"run_id": "r2", "attempt": 1, "outcome": "regressed", "before_fingerprint": "ok", "after_fingerprint": "bad", "estimated_cost_usd": 0.3},
        {"run_id": "r2", "attempt": 1, "outcome": "unverified", "estimated_cost_usd": "unknown"},
    ])
    assert result["attempts_total"] == 4
    assert result["verified_attempts"] == 3
    assert result["positive_outcomes"] == 1
    assert result["positive_rate_verified"] == 0.3333
    assert result["regression_rate_verified"] == 0.3333
    assert result["estimated_cost_usd_total"] == 0.6
    assert result["estimated_cost_records_invalid"] == 1
    assert result["repeated_before_fingerprints"] == 1
    assert result["duplicate_run_attempt_keys"] == 1
    assert result["promotion_allowed"] is False


def test_empty_history_has_null_rates_and_no_cost():
    result = summarize_repair_history([])
    assert result["attempts_total"] == 0
    assert result["positive_rate_verified"] is None
    assert result["estimated_cost_usd_total"] == 0
    assert result["human_review_required"] is True


def test_invalid_outcomes_and_negative_cost_are_not_successes():
    result = summarize_repair_history([
        {"outcome": "success_but_unrecognized", "estimated_cost_usd": -2},
        None,
    ])
    assert result["outcomes"]["unverified"] == 1
    assert result["positive_outcomes"] == 0
    assert result["estimated_cost_records_invalid"] == 1
