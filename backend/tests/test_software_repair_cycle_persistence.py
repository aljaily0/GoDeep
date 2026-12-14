import json
from types import SimpleNamespace

from app.software_repair_persistence import persist_cycle_repair_results


class Query:
    def __init__(self, db):
        self.db = db
        self.filters = {}
    def filter_by(self, **kwargs):
        self.filters = kwargs
        return self
    def first(self):
        return self.db.rows.get((self.filters['run_id'], self.filters['attempt']))


class FakeDB:
    def __init__(self):
        self.rows = {}
        self.added = []
        self.flush_count = 0
    def query(self, _model):
        return Query(self)
    def add(self, row):
        self.added.append(row)
        self.rows[(row.run_id, row.attempt)] = row
    def flush(self):
        self.flush_count += 1


def _run():
    return SimpleNamespace(id=8, company_id=2, project_id=3, requested_by=4)


def test_cycle_results_update_staged_unverified_record_without_raw_output():
    db = FakeDB()
    staged = SimpleNamespace(run_id='8', attempt=1, outcome='unverified',
        before_fingerprint=None, after_fingerprint=None, evidence_json='{}')
    db.rows[('8', 1)] = staged
    result = {'attempts': [{'attempt': 1, 'comparison': {
        'status': 'improved', 'comparable': True, 'regression': False,
        'reason': 'post_repair_tests_passed',
        'before_fingerprint': 'before-hash', 'after_fingerprint': 'after-hash',
        'test_counts_before': {'failed': 2}, 'test_counts_after': {'passed': 4},
    }, 'test_report': {'stdout': 'PRIVATE OUTPUT SHOULD NOT PERSIST'}}]}
    summary = persist_cycle_repair_results(db, run=_run(), cycle_result=result)
    assert summary == {'created': 0, 'updated': 1, 'unchanged': 0}
    assert staged.outcome == 'improved'
    assert staged.before_fingerprint == 'before-hash'
    assert 'PRIVATE OUTPUT' not in staged.evidence_json
    evidence = json.loads(staged.evidence_json)
    assert evidence['human_review_required'] is True
    assert evidence['promotion_allowed'] is False


def test_cycle_result_without_comparable_test_execution_stays_unverified():
    db = FakeDB()
    result = {'attempts': [{'attempt': 1, 'comparison': {
        'status': 'improved', 'comparable': False, 'reason': 'tests_missing'}}]}
    summary = persist_cycle_repair_results(db, run=_run(), cycle_result=result)
    assert summary == {'created': 1, 'updated': 0, 'unchanged': 0}
    assert db.added[0].outcome == 'unverified'


def test_cycle_does_not_overwrite_non_placeholder_outcome():
    db = FakeDB()
    existing = SimpleNamespace(run_id='8', attempt=1, outcome='regressed')
    db.rows[('8', 1)] = existing
    result = {'attempts': [{'attempt': 1, 'comparison': {
        'status': 'improved', 'comparable': True, 'reason': 'test'}}]}
    summary = persist_cycle_repair_results(db, run=_run(), cycle_result=result)
    assert summary == {'created': 0, 'updated': 0, 'unchanged': 1}
    assert existing.outcome == 'regressed'
