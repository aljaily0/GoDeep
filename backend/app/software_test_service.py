"""Orchestrate isolated tests and persist their result against an approved run.

This module is a CLI/service boundary, not an HTTP endpoint. It never executes tests
on the host; execution is delegated to software_test_runner's Docker-only runner.
"""
from __future__ import annotations
import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from app.db import SessionLocal
from app.rls_system import mark_system
from app.models import AuditLog, SoftwareTaskRun
from app.software_test_runner import run_tests


def record_test_result(run_id: int, workspace: Path, *, image: str, timeout: int) -> dict:
    root = workspace.expanduser().resolve(strict=True)
    db = mark_system(SessionLocal(), "software_test_service")     # CLI addressed by run id only (docs/01-architecture/data-architecture/STRICT_RLS.md)
    try:
        run = db.query(SoftwareTaskRun).filter_by(id=run_id).with_for_update().first()
        if run is None:
            raise LookupError("run_not_found")
        if run.status != "completed" or run.execution_mode != "model_assisted_generation":
            raise ValueError("run_not_ready_for_tests")
        expected = (root / f"company-{run.company_id}" / f"project-{run.project_id}" / f"run-{run.id}").resolve(strict=True)
        actual = Path(run.artifact_path).resolve(strict=True) if run.artifact_path else None
        if actual != expected or not expected.is_dir():
            raise ValueError("artifact_path_mismatch")
        report = run_tests(expected, image=image, timeout=timeout)
        # Keep generation lifecycle status intact; persist test outcome as a nested result.
        try:
            existing = json.loads(run.result_json or "{}")
        except (ValueError, TypeError):
            existing = {}
        if not isinstance(existing, dict):
            existing = {}
        existing["test_result"] = report
        run.result_json = json.dumps(existing, ensure_ascii=False)
        run.updated_at = datetime.now(timezone.utc)
        db.add(AuditLog(
            company_id=run.company_id,
            actor_user_id=None,
            action="software_task.tests_recorded",
            entity_type="software_task_run",
            entity_id=str(run.id),
            details=json.dumps({
                "test_status": report.get("status", "blocked"),
                "tests_executed": bool(report.get("tests_executed")),
                "return_code": report.get("return_code"),
            }, ensure_ascii=False),
        ))
        db.commit()
        return {"run_id": run.id, "run_status": run.status, "test_result": report, "persisted": True}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run isolated tests for a completed software run and persist the result.")
    parser.add_argument("run_id", type=int)
    parser.add_argument("--workspace", default=os.getenv("SOFTWARE_WORKSPACE_ROOT", "software_workspaces"))
    parser.add_argument("--image", default="python:3.12-slim", help="Locally available image; never pulled automatically")
    parser.add_argument("--timeout", type=int, default=60)
    args = parser.parse_args()
    try:
        result = record_test_result(args.run_id, Path(args.workspace), image=args.image, timeout=args.timeout)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["test_result"].get("status") == "passed" else 1
    except Exception as exc:
        print(json.dumps({"persisted": False, "error": str(exc)[:500]}, ensure_ascii=False))
        return 2

if __name__ == "__main__":
    raise SystemExit(main())
