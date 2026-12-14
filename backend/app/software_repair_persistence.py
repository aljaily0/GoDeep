"""Safe conversion and persistence helpers for Software Factory repair evidence."""
from __future__ import annotations

import json
from typing import Any, Mapping

_ALLOWED_OUTCOMES = {"improved", "still_passing", "not_fixed", "regressed", "unverified"}


def cycle_result_to_repair_records(cycle_result: Mapping[str, Any], *, run_id: str) -> list[dict[str, Any]]:
    """Convert a repair-cycle report to bounded API-compatible records; never writes data."""
    if not isinstance(cycle_result, Mapping):
        raise TypeError("cycle_result must be a mapping")
    if not isinstance(run_id, str) or not run_id.strip() or len(run_id) > 100:
        raise ValueError("run_id must be a non-empty string of at most 100 characters")
    attempts = cycle_result.get("attempts", [])
    if not isinstance(attempts, list):
        raise ValueError("cycle_result attempts must be a list")
    records: list[dict[str, Any]] = []
    for index, item in enumerate(attempts, start=1):
        if not isinstance(item, Mapping):
            continue
        number = item.get("attempt", index)
        if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= 10000:
            continue
        comparison = item.get("comparison")
        if not isinstance(comparison, Mapping):
            comparison = {}
        outcome = comparison.get("status", "unverified")
        if outcome not in _ALLOWED_OUTCOMES:
            outcome = "unverified"
        before_fp, after_fp = comparison.get("before_fingerprint"), comparison.get("after_fingerprint")
        records.append({
            "run_id": run_id, "attempt": number, "outcome": outcome,
            "before_fingerprint": before_fp if isinstance(before_fp, str) and len(before_fp) <= 128 else None,
            "after_fingerprint": after_fp if isinstance(after_fp, str) and len(after_fp) <= 128 else None,
            "evidence": {
                "reason": comparison.get("reason") if isinstance(comparison.get("reason"), str) else "outcome_not_provided",
                "comparable": comparison.get("comparable") is True,
                "regression": comparison.get("regression") if isinstance(comparison.get("regression"), bool) else None,
                "test_counts_before": comparison.get("test_counts_before") if isinstance(comparison.get("test_counts_before"), dict) else None,
                "test_counts_after": comparison.get("test_counts_after") if isinstance(comparison.get("test_counts_after"), dict) else None,
                "human_review_required": True, "promotion_allowed": False,
            },
        })
    return records


def persist_worker_repair_evidence(db, *, run: Any, attempt: int, staging: Mapping[str, Any] | None) -> bool:
    """Persist an idempotent, unverified worker record for a staged repair attempt.

    Returns False if the attempt already exists. Staging is not evidence of a fix,
    so this helper never records a positive outcome or enables promotion.
    """
    from app.models import SoftwareRepairAttempt
    if isinstance(attempt, bool) or not isinstance(attempt, int) or not 1 <= attempt <= 10000:
        raise ValueError("attempt must be between 1 and 10000")
    run_id = str(run.id)
    existing = db.query(SoftwareRepairAttempt.id).filter_by(
        company_id=run.company_id, project_id=run.project_id,
        run_id=run_id, attempt=attempt,
    ).first()
    if existing:
        return False
    status = staging.get("status", "unknown") if isinstance(staging, Mapping) else "unknown"
    reason = staging.get("reason") if isinstance(staging, Mapping) else None
    evidence = {
        "source": "software_worker", "phase": "repair_workspace_staging",
        "staging_status": str(status)[:80],
        "reason": reason[:300] if isinstance(reason, str) else None,
        "tests_executed_for_repair": False,
        "human_review_required": True, "promotion_allowed": False,
    }
    db.add(SoftwareRepairAttempt(
        company_id=run.company_id, project_id=run.project_id, run_id=run_id,
        attempt=attempt, outcome="unverified", before_fingerprint=None,
        after_fingerprint=None, estimated_cost_usd=None,
        evidence_json=json.dumps(evidence, ensure_ascii=False), created_by=run.requested_by,
    ))
    db.flush()
    return True


def persist_cycle_repair_results(db, *, run: Any, cycle_result: Mapping[str, Any]) -> dict[str, int]:
    """Persist evaluated cycle attempts for a known run, updating staged placeholders.

    Only records with explicit before/after test execution can retain a verified
    outcome. Workspace paths and raw test output are deliberately not persisted.
    Caller owns the surrounding transaction and must commit or roll back.
    """
    from app.models import SoftwareRepairAttempt

    if not isinstance(cycle_result, Mapping):
        raise TypeError("cycle_result must be a mapping")
    run_id = str(run.id)
    records = cycle_result_to_repair_records(cycle_result, run_id=run_id)
    created = updated = unchanged = 0
    for record in records:
        evidence = record["evidence"]
        # Do not trust an outcome label by itself; evaluator must confirm both test runs.
        if evidence.get("comparable") is not True:
            record["outcome"] = "unverified"
        encoded = json.dumps(evidence, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        existing = db.query(SoftwareRepairAttempt).filter_by(
            company_id=run.company_id, project_id=run.project_id,
            run_id=run_id, attempt=record["attempt"],
        ).first()
        if existing is not None:
            # Never downgrade or overwrite a previously reviewed/non-placeholder record.
            if existing.outcome != "unverified":
                unchanged += 1
                continue
            existing.outcome = record["outcome"]
            existing.before_fingerprint = record["before_fingerprint"]
            existing.after_fingerprint = record["after_fingerprint"]
            existing.evidence_json = encoded
            updated += 1
        else:
            db.add(SoftwareRepairAttempt(
                company_id=run.company_id, project_id=run.project_id, run_id=run_id,
                attempt=record["attempt"], outcome=record["outcome"],
                before_fingerprint=record["before_fingerprint"],
                after_fingerprint=record["after_fingerprint"], estimated_cost_usd=None,
                evidence_json=encoded, created_by=run.requested_by,
            ))
            created += 1
    db.flush()
    return {"created": created, "updated": updated, "unchanged": unchanged}


def persist_worker_repair_cycle_report(db, *, run: Any, cycle_result: Mapping[str, Any]) -> dict[str, Any]:
    """Upsert a sanitized report for the worker's completed repair decision.

    This records what the worker actually knows; staging-only outcomes remain
    unverified. The caller owns the transaction and must commit/rollback.
    """
    from app.models import SoftwareRepairCycleReport
    from app.software_repair_report import build_repair_cycle_report

    if not isinstance(cycle_result, Mapping):
        raise TypeError("cycle_result must be a mapping")
    report = build_repair_cycle_report(cycle_result)
    encoded = json.dumps(report, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > 100_000:
        raise ValueError("repair cycle report exceeds 100 KB")
    row = db.query(SoftwareRepairCycleReport).filter_by(
        company_id=run.company_id, project_id=run.project_id, run_id=run.id
    ).first()
    created = row is None
    if created:
        row = SoftwareRepairCycleReport(
            company_id=run.company_id, project_id=run.project_id, run_id=run.id,
            report_json=encoded, created_by=run.requested_by,
        )
        db.add(row)
    else:
        row.report_json = encoded
        row.created_by = run.requested_by
    db.flush()
    return {"created": created, "report_id": row.id, "status": report["status"],
            "human_review_required": True, "promotion_allowed": False}
