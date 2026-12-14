import json
from types import SimpleNamespace

import pytest

from app.software_repair_persistence import persist_worker_repair_cycle_report


class Query:
    def __init__(self, result=None):
        self.result = result
        self.filters = None

    def filter_by(self, **kwargs):
        self.filters = kwargs
        return self

    def first(self):
        return self.result


class FakeDB:
    def __init__(self, existing=None):
        self.existing = existing
        self.added = []
        self.flushed = 0

    def query(self, _column):
        return Query(self.existing)

    def add(self, row):
        self.added.append(row)
        self.existing = row

    def flush(self):
        self.flushed += 1


def test_worker_report_is_persisted_sanitized_and_never_promotes():
    db = FakeDB()
    run = SimpleNamespace(id=42, company_id=7, project_id=9, requested_by=3)
    result = persist_worker_repair_cycle_report(db, run=run, cycle_result={
        "status": "unverified", "accepted": False,
        "attempts": [{"attempt": 1, "status": "staged", "stdout": "secret output",
                      "comparison": {"status": "improved", "before_fingerprint": "a" * 64}}],
    })
    assert result["created"] is True
    row = db.added[0]
    report = json.loads(row.report_json)
    assert row.company_id == 7 and row.project_id == 9 and row.run_id == 42
    assert report["status"] == "unverified"
    assert report["human_review_required"] is True
    assert report["promotion_allowed"] is False
    assert "secret output" not in row.report_json
    assert db.flushed == 1


def test_worker_report_updates_existing_run_report():
    existing = SimpleNamespace(report_json="{}", created_by=1, id=10)
    db = FakeDB(existing=existing)
    run = SimpleNamespace(id=42, company_id=7, project_id=9, requested_by=3)
    result = persist_worker_repair_cycle_report(db, run=run, cycle_result={"status": "unverified", "attempts": []})
    assert result["created"] is False
    assert existing.created_by == 3
    assert json.loads(existing.report_json)["promotion_allowed"] is False


def test_worker_report_rejects_oversized_payload():
    db = FakeDB()
    run = SimpleNamespace(id=42, company_id=7, project_id=9, requested_by=3)
    with pytest.raises(ValueError, match="100 KB"):
        persist_worker_repair_cycle_report(db, run=run, cycle_result={
            "status": "unverified", "attempts": [{"attempt": i + 1, "comparison": {"changed_files": [
                {"path": (str(j) + "x" * 490), "before_sha256": "a" * 64, "after_sha256": "b" * 64}
                for j in range(200)
            ]}} for i in range(5)]
        })
