import json
from types import SimpleNamespace

from app.software_worker import _write_bundle


def test_worker_writes_bundle_without_executing_code(tmp_path):
    run = SimpleNamespace(id=7, company_id=2, project_id=3, request_id="req-test-0001")
    project = SimpleNamespace(id=3, name="Demo Project", objective="Build a sample service")
    task = SimpleNamespace(id=11, title="Implement API", description="Create endpoints", role="backend",
                           priority="high", dependencies_json="[5]")
    target, result = _write_bundle(tmp_path, run, project, task)
    payload = json.loads((target / "task_bundle.json").read_text(encoding="utf-8"))
    assert payload["task"]["dependencies"] == [5]
    assert payload["execution_policy"]["arbitrary_code_execution"] is False
    assert result["execution"] == "bundle_created_no_code_executed"
    assert (target / "WORK_PACKAGE.md").exists()
    assert (target / "worker_result.json").exists()


def test_stale_recovery_rejects_unsafe_timeout():
    from app.software_worker import recover_stale_runs
    import pytest
    with pytest.raises(ValueError):
        recover_stale_runs(None, stale_after_minutes=1)
