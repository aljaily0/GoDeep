import json
from pathlib import Path


def test_repair_cycle_report_model_has_tenant_scope_and_unique_run_key():
    from app.models import SoftwareRepairCycleReport
    assert SoftwareRepairCycleReport.__tablename__ == "software_repair_cycle_reports"
    constraints = [c for c in SoftwareRepairCycleReport.__table__.constraints if c.__class__.__name__ == "UniqueConstraint"]
    assert any(tuple(c.columns.keys()) == ("company_id", "project_id", "run_id") for c in constraints)
    assert "report_json" in SoftwareRepairCycleReport.__table__.columns


def test_report_migration_follows_repair_attempt_migration_and_is_guarded():
    path = Path(__file__).parents[1] / "alembic" / "versions" / "0019_software_repair_cycle_reports.py"
    source = path.read_text(encoding="utf-8")
    assert 'down_revision = "0018_software_repair_attempts"' in source
    assert 'if "software_repair_cycle_reports" not in tables:' in source
    assert "uq_repair_cycle_report_run" in source


def test_report_json_is_serializable_and_never_promotes():
    from app.software_repair_report import build_repair_cycle_report
    report = build_repair_cycle_report({"status": "accepted_pending_review", "accepted": True, "attempts": []})
    encoded = json.dumps(report, allow_nan=False)
    assert json.loads(encoded)["human_review_required"] is True
    assert json.loads(encoded)["promotion_allowed"] is False
