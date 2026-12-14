"""Bounded repair-cycle coordinator for staged Software Factory artifacts.

The coordinator does not call a model itself. A trusted provider callback supplies
patch payloads; every patch is applied to a fresh staged attempt and tests are run
using the existing Docker-only test runner. It never copies accepted changes back
into the original workspace or deploys them.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping

from .software_acceptance import evaluate_acceptance
from .software_repair_adapter import apply_repair_payload
from .software_repair_workspace import stage_repair_attempt
from .software_repair_evaluation import evaluate_repair_change
from .software_test_runner import run_tests
from .software_repair_budget import RepairBudget, budgeted_repair_provider

MAX_ATTEMPTS = 5

RepairProvider = Callable[[Mapping[str, Any], int, Path], Mapping[str, Any] | None]
TestRunner = Callable[[Path], dict[str, Any]]


def run_bounded_repair_cycle(
    source_root: str | Path,
    attempts_root: str | Path,
    *,
    run_id: int,
    repair_provider: RepairProvider,
    max_attempts: int = 2,
    test_runner: TestRunner | None = None,
    repair_budget: RepairBudget | None = None,
) -> dict[str, Any]:
    """Run tests, request bounded patches, and retest staged copies only.

    Provider receives the previous test report, 1-based attempt number, and staged
    workspace path. It must return an adapter payload or None to stop. If repair_budget
    is supplied, provider calls are guarded and estimated in that budget. The caller
    remains responsible for human review and any later promotion/deployment.
    """
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or not 1 <= max_attempts <= MAX_ATTEMPTS:
        raise ValueError("max_attempts must be between 1 and 5")
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id < 1:
        raise ValueError("run_id must be a positive integer")
    runner = test_runner or (lambda path: run_tests(Path(path)))
    if repair_budget is not None:
        if not isinstance(repair_budget, RepairBudget):
            raise TypeError("repair_budget must be a RepairBudget instance")
        repair_provider = budgeted_repair_provider(repair_provider, repair_budget)
    current_source = Path(source_root).expanduser().resolve(strict=True)
    history: list[dict[str, Any]] = []
    previous_report = runner(current_source)
    decision = evaluate_acceptance(previous_report)
    if decision["accepted"]:
        return {"status": "accepted", "accepted": True, "attempts": history,
                "final_test_report": previous_report, "acceptance": decision,
                "source_modified": False, "deployed": False}

    for attempt in range(1, max_attempts + 1):
        if previous_report.get("tests_executed") is not True or previous_report.get("status") not in {"failed", "error", "timed_out"}:
            return {"status": "unverified", "accepted": False, "attempts": history,
                    "final_test_report": previous_report,
                    "acceptance": evaluate_acceptance(previous_report),
                    "stop_reason": "tests_not_executed_or_not_repairable", "source_modified": False, "deployed": False}
        staged = stage_repair_attempt(current_source, attempts_root, run_id=run_id, attempt=attempt)
        workspace = Path(staged["workspace_path"])
        payload = repair_provider(previous_report, attempt, workspace)
        if payload is None:
            history.append({"attempt": attempt, "status": "repair_provider_stopped", "tests_before": previous_report.get("status")})
            return {"status": "repair_stopped", "accepted": False, "attempts": history,
                    "final_test_report": previous_report, "acceptance": evaluate_acceptance(previous_report),
                    "stop_reason": "repair_provider_returned_no_patch", "source_modified": False, "deployed": False}
        patch_report = apply_repair_payload(workspace, payload, attempt=attempt)
        test_report = runner(workspace)
        acceptance = evaluate_acceptance(test_report)
        comparison = evaluate_repair_change(previous_report, test_report, patch_report)
        history.append({"attempt": attempt, "workspace_path": str(workspace),
                        "patch_report": patch_report, "test_report_before": previous_report,
                        "test_report": test_report, "comparison": comparison,
                        "acceptance": acceptance})
        if acceptance["accepted"]:
            return {"status": "accepted_pending_review", "accepted": True, "attempts": history,
                    "final_test_report": test_report, "acceptance": acceptance,
                    "final_comparison": comparison,
                    "stop_reason": "tests_passed_human_review_required", "source_modified": False, "deployed": False}
        if test_report.get("tests_executed") is not True or test_report.get("status") not in {"failed", "error", "timed_out"}:
            return {"status": "unverified", "accepted": False, "attempts": history,
                    "final_test_report": test_report, "acceptance": acceptance,
                    "final_comparison": comparison,
                    "stop_reason": "tests_not_executed_or_not_repairable", "source_modified": False, "deployed": False}
        previous_report = test_report
        current_source = workspace

    return {"status": "attempt_limit_reached", "accepted": False, "attempts": history,
            "final_test_report": previous_report, "acceptance": evaluate_acceptance(previous_report),
            "final_comparison": history[-1].get("comparison") if history else None,
            "stop_reason": "max_attempts_reached", "source_modified": False, "deployed": False}
