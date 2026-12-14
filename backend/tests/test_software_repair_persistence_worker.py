import json
from types import SimpleNamespace

import pytest

from app.software_repair_persistence import persist_worker_repair_evidence


class Query:
    def __init__(self, result=None):
        self.result = result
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
    def flush(self):
        self.flushed += 1


def test_worker_persists_staging_as_unverified_and_never_promotes():
    db = FakeDB()
    run = SimpleNamespace(id=42, company_id=7, project_id=9, requested_by=3)
    assert persist_worker_repair_evidence(db, run=run, attempt=1,
        staging={"status": "staged_waiting_for_repair_adapter"}) is True
    row = db.added[0]
    assert row.run_id == "42" and row.attempt == 1
    assert row.outcome == "unverified"
    evidence = json.loads(row.evidence_json)
    assert evidence["human_review_required"] is True
    assert evidence["promotion_allowed"] is False
    assert evidence["tests_executed_for_repair"] is False
    assert db.flushed == 1


def test_worker_persistence_is_idempotent_for_existing_attempt():
    db = FakeDB(existing=(123,))
    run = SimpleNamespace(id=42, company_id=7, project_id=9, requested_by=3)
    assert persist_worker_repair_evidence(db, run=run, attempt=1, staging={}) is False
    assert db.added == []
    assert db.flushed == 0


@pytest.mark.parametrize("attempt", [0, -1, 10001, True, "1"])
def test_worker_persistence_rejects_invalid_attempt_number(attempt):
    db = FakeDB()
    run = SimpleNamespace(id=42, company_id=7, project_id=9, requested_by=3)
    with pytest.raises(ValueError):
        persist_worker_repair_evidence(db, run=run, attempt=attempt, staging={})
