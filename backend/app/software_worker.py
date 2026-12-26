"""Controlled software-task worker.

This worker creates auditable task bundles and deterministic Python starter scaffolds.
It never executes generated code, shell commands, package managers, Git hooks, or deployment operations.
"""
from __future__ import annotations
import argparse
import ast
import json
import os
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

from sqlalchemy import update
from app.db import SessionLocal
from app.rls_system import mark_system
from app.problem import correlation_scope
from app.observability import configure_worker_logging
from app.models import AuditLog, SoftwareProject, SoftwareTask, SoftwareTaskRun
from app.software_codegen import generate_source_ex
from app.software_test_runner import run_tests, DEFAULT_IMAGE
from app.software_run_lifecycle import transition_run, record_run_event
from app.software_acceptance import evaluate_acceptance
from app.software_repair_policy import plan_repair, DEFAULT_MAX_ATTEMPTS
from app.software_repair_workspace import stage_repair_attempt
from app.software_repair_persistence import persist_worker_repair_evidence, persist_cycle_repair_results, persist_worker_repair_cycle_report


def _utcnow():
    return datetime.now(timezone.utc)


def _kill_scope(db, company_id) -> str | None:
    """Emergency Stop for the software factory: the same switches every governed path honours ('global'/'tenant').
    Fail closed: when the switches cannot be read the worker treats the tenant as stopped ('unavailable')."""
    try:
        from app.agent_kernel import get_agent_kernel
        return get_agent_kernel().kill_switch_scope(db, company_id)
    except Exception:  # noqa: BLE001
        return "unavailable"


def _write_bundle(root: Path, run: SoftwareTaskRun, project: SoftwareProject, task: SoftwareTask) -> tuple[Path, dict]:
    # Path segments are numeric database IDs only; user-controlled names are never paths.
    target = root / f"company-{run.company_id}" / f"project-{run.project_id}" / f"run-{run.id}"
    target.mkdir(parents=True, exist_ok=True)
    payload = {
        "format_version": 1,
        "run_id": run.id,
        "request_id": run.request_id,
        "company_id": run.company_id,
        "project": {"id": project.id, "name": project.name, "objective": project.objective},
        "task": {"id": task.id, "title": task.title, "description": task.description,
                 "role": task.role, "priority": task.priority,
                 "dependencies": json.loads(task.dependencies_json or "[]")},
        "execution_policy": {
            "mode": "model_assisted_source_generation_no_execution",
            "shell_execution": False,
            "arbitrary_code_execution": False,
            "network_access": False,
            "deployment": False,
        },
        "created_at": _utcnow().isoformat(),
    }
    (target / "task_bundle.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # Model-assisted generation is optional; all generated content remains untrusted.
    # It is only written and parsed, never imported or executed by this worker.
    source_code, test_code, generation_mode, ai_provenance = generate_source_ex(project, task)
    source_dir = target / "generated" / "src"
    tests_dir = target / "generated" / "tests"
    source_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.mkdir(parents=True, exist_ok=True)
    module_name = f"task_{task.id}"
    source_path = source_dir / f"{module_name}.py"
    test_path = tests_dir / f"test_{module_name}.py"
    source_path.write_text(source_code, encoding="utf-8")
    test_path.write_text(test_code, encoding="utf-8")
    # Static syntax validation only: do not import or execute generated files.
    ast.parse(source_code, filename=str(source_path))
    ast.parse(test_code, filename=str(test_path))

    brief = f"""# Task work package\n\n## Project\n{project.name}\n\n## Objective\n{project.objective or 'Not specified'}\n\n## Task\n{task.title}\n\n## Role\n{task.role}\n\n## Priority\n{task.priority}\n\n## Description\n{task.description or 'No description supplied.'}\n\n## Dependencies\n{', '.join(map(str, json.loads(task.dependencies_json or '[]'))) or 'None recorded'}\n\n## Required next steps\n1. Review the requirements and acceptance criteria.\n2. Implement changes in a separately provisioned, isolated development environment.\n3. Run relevant automated tests and security checks there.\n4. Attach test evidence and request human review before merging or deploying.\n\n## Worker limitations\nThis bundle contains generated Python source and a test template. Generation mode is recorded in worker_result.json. Files passed AST syntax parsing only. The tests were NOT executed, implementation is NOT certified complete, and no generated code or shell command was run.\n"""
    (target / "WORK_PACKAGE.md").write_text(brief, encoding="utf-8")
    result = {
        "artifact_count": 4,
        "artifacts": ["task_bundle.json", "WORK_PACKAGE.md", f"generated/src/{module_name}.py", f"generated/tests/test_{module_name}.py"],
        "execution": "bundle_created_no_code_executed",
        "static_syntax_validation": "passed",
        "generation_mode": generation_mode,
        "ai_provenance": ai_provenance,
        "tests_run": False,
        "application_implementation_complete": False,
    }
    (target / "worker_result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return target, result



def recover_stale_runs(db, *, stale_after_minutes: int = 30) -> int:
    """Return abandoned worker leases to the approved queue after a conservative timeout.

    Artifacts are keyed by run ID, so retrying replaces the same run bundle rather than
    creating a second run. This does not execute anything and never changes approval state.
    """
    if stale_after_minutes < 5 or stale_after_minutes > 1440:
        raise ValueError("stale_after_minutes must be between 5 and 1440")
    cutoff = _utcnow() - timedelta(minutes=stale_after_minutes)
    stale = db.query(SoftwareTaskRun).filter(
        SoftwareTaskRun.status == "running",
        SoftwareTaskRun.updated_at < cutoff,
    ).all()
    recovered = 0
    for run in stale:
        previous_status = run.status
        transition_run(run, "approved_waiting_for_worker")
        record_run_event(db, run, "stale_run_requeued", from_status=previous_status, to_status=run.status, details={"reason": "worker_lease_expired", "stale_after_minutes": stale_after_minutes})
        run.updated_at = _utcnow()
        db.add(AuditLog(
            company_id=run.company_id, actor_user_id=None,
            action="software_task.stale_run_requeued",
            entity_type="software_task_run", entity_id=str(run.id),
            details=json.dumps({"reason": "worker_lease_expired",
                                "stale_after_minutes": stale_after_minutes}),
        ))
        recovered += 1
    if recovered:
        db.commit()
    return recovered


def process_one(root: Path, *, run_isolated_tests: bool = True, test_image: str = DEFAULT_IMAGE, test_timeout: int = 60, stale_after_minutes: int = 30) -> bool:
    """One worker pass under a fresh `wrk-` correlation id (software runs carry no request correlation); never leaks."""
    with correlation_scope(None):
        return _process_one(root, run_isolated_tests=run_isolated_tests, test_image=test_image, test_timeout=test_timeout,
                            stale_after_minutes=stale_after_minutes)


def _process_one(root: Path, *, run_isolated_tests: bool = True, test_image: str = DEFAULT_IMAGE, test_timeout: int = 60, stale_after_minutes: int = 30) -> bool:
    db = mark_system(SessionLocal(), "software_worker")    # claims runs of any tenant (docs/01-architecture/data-architecture/STRICT_RLS.md)
    run_id = None
    try:
        recover_stale_runs(db, stale_after_minutes=stale_after_minutes)
        candidate = None
        # Emergency Stop: a stopped tenant's runs stay queued (never claimed); other tenants are not starved by them.
        for queued in db.query(SoftwareTaskRun).filter_by(status="approved_waiting_for_worker").order_by(
                SoftwareTaskRun.created_at.asc()).limit(50):
            scope = _kill_scope(db, queued.company_id)
            if scope is None:
                candidate = queued
                break
            if scope in ("global", "unavailable"):
                break
        if candidate is None:
            return False
        # Conditional claim prevents two workers from claiming the same request.
        previous_status = candidate.status
        claim = db.execute(update(SoftwareTaskRun).where(
            SoftwareTaskRun.id == candidate.id,
            SoftwareTaskRun.status == "approved_waiting_for_worker"
        ).values(status="running", updated_at=_utcnow()))
        if claim.rowcount != 1:
            db.rollback()
            return False
        run_id = candidate.id
        # The SQL conditional update above is the concurrency-safe claim.
        db.commit()
        run = db.query(SoftwareTaskRun).filter_by(id=run_id).first()
        record_run_event(db, run, "worker_claimed", from_status=previous_status, to_status="running")
        db.commit()
        run = db.query(SoftwareTaskRun).filter_by(id=run_id).first()
        project = db.query(SoftwareProject).filter_by(id=run.project_id, company_id=run.company_id).first()
        task = db.query(SoftwareTask).filter_by(id=run.task_id, project_id=run.project_id, company_id=run.company_id).first()
        if project is None or task is None:
            raise RuntimeError("Project or task no longer exists")
        target, result = _write_bundle(root, run, project, task)
        # Optional automated testing occurs only after approval and only in the Docker-only runner.
        # Missing Docker/image produces a blocked report; there is deliberately no host fallback.
        stop_scope = _kill_scope(db, run.company_id) if run_isolated_tests else None   # re-checked before Docker
        if stop_scope is not None:
            test_report = {"status": "blocked", "tests_executed": False, "reason": "kill_switch_active",
                           "scope": stop_scope}
            (target / "test_result.json").write_text(json.dumps(test_report, ensure_ascii=False, indent=2), encoding="utf-8")
            result["test_result"] = test_report
            result["tests_run"] = False
        elif run_isolated_tests:
            try:
                test_report = run_tests(target, image=test_image, timeout=test_timeout)
            except Exception as test_exc:
                test_report = {"status": "blocked", "tests_executed": False,
                               "reason": str(test_exc)[:500]}
                (target / "test_result.json").write_text(
                    json.dumps(test_report, ensure_ascii=False, indent=2), encoding="utf-8")
            result["test_result"] = test_report
            result["tests_run"] = bool(test_report.get("tests_executed"))
        else:
            result["test_result"] = {"status": "skipped", "tests_executed": False,
                                      "reason": "disabled_by_worker_configuration"}
        # Execution may finish while quality acceptance remains rejected/unverified.
        # Keep lifecycle status distinct from the acceptance gate to avoid false success.
        result["acceptance"] = evaluate_acceptance(result.get("test_result"))
        # Persist an evidence-based repair decision. This worker intentionally does not
        # mutate generated source: a separate, approved isolated repair adapter is required.
        repair_decision = plan_repair(result.get("test_result"), attempt=0, max_attempts=DEFAULT_MAX_ATTEMPTS)
        repair_attempts = [{
            "attempt": 0,
            "phase": "initial_generation",
            "test_status": result.get("test_result", {}).get("status"),
            "tests_executed": result.get("test_result", {}).get("tests_executed") is True,
            "decision": repair_decision.get("action"),
            "reason": repair_decision.get("reason"),
            "recorded_at": _utcnow().isoformat(),
        }]
        staged_repair = None
        if repair_decision.get("action") == "repair":
            try:
                staged_repair = stage_repair_attempt(
                    target, root / "repair_attempts", run_id=run.id,
                    attempt=int(repair_decision.get("attempt", 1)))
            except Exception as stage_exc:
                staged_repair = {"status": "staging_failed", "reason": str(stage_exc)[:300]}
            staged_attempt_number = int(repair_decision.get("attempt", 1))
            # Persist staging evidence in the same database transaction as the run result.
            # A staged workspace is not a successful fix; its outcome remains unverified.
            try:
                persist_worker_repair_evidence(db, run=run, attempt=staged_attempt_number, staging=staged_repair)
            except Exception as persist_exc:
                # Do not silently claim persistence succeeded. Fail the run transaction so
                # the worker's normal failure handling can preserve a consistent state.
                raise RuntimeError(f"repair evidence persistence failed: {persist_exc}") from persist_exc
            repair_attempts.append({
                "attempt": staged_attempt_number,
                "phase": "repair_workspace_staging",
                "decision": "staged" if staged_repair.get("status") == "staged_waiting_for_repair_adapter" else "stop",
                "status": staged_repair.get("status"),
                "persisted": True,
                "outcome": "unverified",
                "recorded_at": _utcnow().isoformat(),
            })
        result["repair"] = {
            "decision": repair_decision,
            "attempts": repair_attempts,
            "staged_workspace": staged_repair,
            "automatic_code_modification": False,
            "next_step": "requires_repair_adapter_and_retest" if staged_repair and staged_repair.get("status") == "staged_waiting_for_repair_adapter" else ("repair_staging_failed" if staged_repair else "none"),
        }
        # Persist evaluated comparison records in the same transaction as this run.
        # Staging/initial-generation entries without comparison evidence are excluded;
        # they must not be mistaken for evaluated repair attempts.
        evaluated_attempts = [item for item in repair_attempts if isinstance(item.get("comparison"), dict)]
        persistence_summary = persist_cycle_repair_results(
            db, run=run, cycle_result={"attempts": evaluated_attempts}
        )
        result["repair"]["persistence"] = persistence_summary
        # Persist a sanitized report alongside the run transaction. The current worker
        # only stages repair work, so the report must not claim a verified fix.
        report_input = {
            "status": "unverified",
            "accepted": False,
            "stop_reason": result["repair"].get("next_step", "none"),
            "attempts": evaluated_attempts,
        }
        report_summary = persist_worker_repair_cycle_report(db, run=run, cycle_result=report_input)
        result["repair"]["report_persistence"] = report_summary
        previous_status = run.status
        transition_run(run, "completed")
        record_run_event(db, run, "run_completed", from_status=previous_status, to_status=run.status, details={"test_status": result["test_result"].get("status"), "tests_executed": result["test_result"].get("tests_executed", False), "acceptance_status": result["acceptance"]["status"]})
        record_run_event(db, run, "quality_gate_evaluated", from_status=run.status, to_status=run.status, details=result["acceptance"])
        record_run_event(db, run, "repair_decision_recorded", from_status=run.status, to_status=run.status, details={"action": repair_decision.get("action"), "reason": repair_decision.get("reason"), "attempt": repair_decision.get("attempt", 0), "max_attempts": repair_decision.get("max_attempts", DEFAULT_MAX_ATTEMPTS), "automatic_code_modification": False})
        run.execution_mode = "model_assisted_generation"
        run.artifact_path = str(target.resolve())
        run.result_json = json.dumps(result, ensure_ascii=False)
        db.add(AuditLog(company_id=run.company_id, actor_user_id=None, action="software_task.source_generated",
                        entity_type="software_task_run", entity_id=str(run.id),
                        details=json.dumps({"artifact_path": run.artifact_path, "code_executed": False,
                                            "test_status": result["test_result"].get("status"),
                                            "tests_executed": result["test_result"].get("tests_executed", False)})))
        db.commit()
        print(f"completed run={run.id} artifacts={run.artifact_path}")
        return True
    except Exception as exc:
        db.rollback()
        if run_id is not None:
            failed = db.query(SoftwareTaskRun).filter_by(id=run_id, status="running").first()
            if failed:
                previous_status = failed.status
                transition_run(failed, "failed")
                record_run_event(db, failed, "run_failed", from_status=previous_status, to_status=failed.status, details={"error": str(exc)[:300]})
                failed.result_json = json.dumps({"error": str(exc)[:500], "code_executed": False}, ensure_ascii=False)
                failed.updated_at = _utcnow()
                db.add(AuditLog(company_id=failed.company_id, actor_user_id=None, action="software_task.worker_failed",
                                entity_type="software_task_run", entity_id=str(failed.id),
                                details=json.dumps({"error": str(exc)[:300]}, ensure_ascii=False)))
                db.commit()
        print(f"worker error run={run_id}: {exc}")
        return True
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description="Generate reviewable Python source artifacts for approved tasks; does not execute generated code.")
    parser.add_argument("--once", action="store_true", help="Process at most one request and exit")
    parser.add_argument("--poll-seconds", type=float, default=5.0, help="Polling interval in continuous mode (minimum 1 second)")
    parser.add_argument("--workspace", default=os.getenv("SOFTWARE_WORKSPACE_ROOT", "software_workspaces"), help="Artifact root directory")
    parser.add_argument("--skip-tests", action="store_true", help="Generate artifacts without attempting isolated tests")
    parser.add_argument("--test-image", default=os.getenv("SOFTWARE_TEST_IMAGE", DEFAULT_IMAGE), help="Locally available Docker image with pytest; never pulled")
    parser.add_argument("--test-timeout", type=int, default=60, help="Isolated test timeout (5-120 seconds)")
    parser.add_argument("--stale-after-minutes", type=int, default=30, help="Requeue abandoned running requests after 5-1440 minutes")
    args = parser.parse_args()
    configure_worker_logging()
    root = Path(args.workspace).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    if args.once:
        process_one(root, run_isolated_tests=not args.skip_tests, test_image=args.test_image, test_timeout=args.test_timeout, stale_after_minutes=args.stale_after_minutes)
        return
    interval = max(1.0, args.poll_seconds)
    print(f"software worker started; workspace={root}; mode=approved_generation_with_optional_docker_tests_no_deployment")
    while True:
        if not process_one(root, run_isolated_tests=not args.skip_tests, test_image=args.test_image, test_timeout=args.test_timeout, stale_after_minutes=args.stale_after_minutes):
            time.sleep(interval)

if __name__ == "__main__":
    main()
