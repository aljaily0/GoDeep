import json
from pathlib import Path
import pytest
from app.software_repair_workspace import stage_repair_attempt
from app.software_repair_adapter import apply_repair_payload


def workspace(tmp_path):
    source = tmp_path / 'source'
    (source / 'generated' / 'src').mkdir(parents=True)
    (source / 'generated' / 'tests').mkdir(parents=True)
    (source / 'generated' / 'src' / 'main.py').write_text('old = True\n')
    (source / 'generated' / 'tests' / 'test_main.py').write_text('def test_ok(): assert True\n')
    return Path(stage_repair_attempt(source, tmp_path / 'attempts', run_id=2, attempt=1)['workspace_path'])


def test_applies_patch_only_to_staged_workspace_and_records_hashes(tmp_path):
    ws = workspace(tmp_path)
    result = apply_repair_payload(ws, {'changes': [{'path': 'generated/src/main.py', 'content': 'new = True\n'}]}, attempt=1)
    assert result['status'] == 'patch_applied_pending_tests'
    assert result['tests_executed'] is False
    assert (ws / 'generated/src/main.py').read_text() == 'new = True\n'
    assert result['changes'][0]['before_sha256'] != result['changes'][0]['after_sha256']
    assert json.loads((ws / 'repair_attempt_1_result.json').read_text())['repair_performed'] is True

@pytest.mark.parametrize('path', ['../secret.py', '/tmp/secret.py', 'task_bundle.json', 'generated/src/../../secret.py'])
def test_rejects_unsafe_paths_without_writing(tmp_path, path):
    ws = workspace(tmp_path)
    with pytest.raises(ValueError):
        apply_repair_payload(ws, {'changes': [{'path': path, 'content': 'bad'}]}, attempt=1)
    assert (ws / 'generated/src/main.py').read_text() == 'old = True\n'


def test_rejects_duplicate_paths_and_bad_attempt(tmp_path):
    ws = workspace(tmp_path)
    payload = {'changes': [{'path': 'generated/src/main.py', 'content': 'x'}, {'path': 'generated/src/main.py', 'content': 'y'}]}
    with pytest.raises(ValueError, match='duplicate'):
        apply_repair_payload(ws, payload, attempt=1)
    with pytest.raises(ValueError, match='attempt'):
        apply_repair_payload(ws, {'changes': [{'path': 'generated/src/main.py', 'content': 'x'}]}, attempt=6)
