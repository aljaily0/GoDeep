from pathlib import Path

import pytest

from app.software_repair_cycle import run_bounded_repair_cycle


def _source(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    (root / "generated" / "src").mkdir(parents=True)
    (root / "generated" / "tests").mkdir(parents=True)
    (root / "generated" / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "generated" / "tests" / "test_app.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    return root


def test_repair_cycle_retests_and_stops_for_human_review(tmp_path):
    source = _source(tmp_path)
    reports = iter([
        {"status": "failed", "tests_executed": True},
        {"status": "passed", "tests_executed": True},
    ])
    def provider(report, attempt, workspace):
        assert report["status"] == "failed"
        return {"changes": [{"path": "generated/src/app.py", "content": "VALUE = 2\n"}]}
    result = run_bounded_repair_cycle(source, tmp_path / "attempts", run_id=3,
                                      repair_provider=provider, test_runner=lambda _: next(reports))
    assert result["status"] == "accepted_pending_review"
    assert result["accepted"] is True
    assert result["source_modified"] is False
    assert result["deployed"] is False
    assert result["final_comparison"]["status"] == "improved"
    assert (source / "generated/src/app.py").read_text() == "VALUE = 1\n"


def test_repair_cycle_stops_when_tests_are_blocked(tmp_path):
    source = _source(tmp_path)
    result = run_bounded_repair_cycle(source, tmp_path / "attempts", run_id=4,
        repair_provider=lambda *_: pytest.fail("provider must not be called"),
        test_runner=lambda _: {"status": "blocked", "tests_executed": False})
    assert result["status"] == "unverified"
    assert result["stop_reason"] == "tests_not_executed_or_not_repairable"


def test_repair_cycle_validates_attempt_limit(tmp_path):
    source = _source(tmp_path)
    with pytest.raises(ValueError):
        run_bounded_repair_cycle(source, tmp_path / "attempts", run_id=5,
            repair_provider=lambda *_: None, max_attempts=6,
            test_runner=lambda _: {"status": "failed", "tests_executed": True})


def test_repair_cycle_honors_exhausted_budget_before_provider(tmp_path):
    from app.software_repair_budget import RepairBudget

    source = _source(tmp_path)
    budget = RepairBudget(budget_usd=0.0, max_calls=1)
    result = run_bounded_repair_cycle(
        source, tmp_path / "attempts", run_id=6,
        repair_provider=lambda *_: pytest.fail("provider must not be called when budget is exhausted"),
        repair_budget=budget,
        test_runner=lambda _: {"status": "failed", "tests_executed": True},
    )
    assert result["status"] == "repair_stopped"
    assert result["stop_reason"] == "repair_provider_returned_no_patch"
    assert budget.calls == 0


def test_repair_cycle_records_provider_budget_usage(tmp_path):
    from app.software_repair_budget import RepairBudget

    source = _source(tmp_path)
    reports = iter([
        {"status": "failed", "tests_executed": True},
        {"status": "passed", "tests_executed": True},
    ])
    budget = RepairBudget(budget_usd=1.0, max_calls=2)
    result = run_bounded_repair_cycle(
        source, tmp_path / "attempts", run_id=7,
        repair_provider=lambda *_: {"changes": [{"path": "generated/src/app.py", "content": "VALUE = 2\n"}]},
        repair_budget=budget,
        test_runner=lambda _: next(reports),
    )
    assert result["status"] == "accepted_pending_review"
    assert budget.calls == 1
    assert budget.ledger[0]["status"] == "patch_returned"
