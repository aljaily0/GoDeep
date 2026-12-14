import json
from pathlib import Path
import pytest
from app.software_repair_workspace import stage_repair_attempt


def test_stages_allowlisted_files_with_hashes_and_preserves_source(tmp_path):
    source = tmp_path / 'source'
    (source / 'generated' / 'src').mkdir(parents=True)
    original = source / 'generated' / 'src' / 'sample.py'
    original.write_text('print("hello")\n', encoding='utf-8')
    (source / 'task_bundle.json').write_text('{"ok":true}', encoding='utf-8')
    (source / 'ignored.bin').write_bytes(b'not copied')
    result = stage_repair_attempt(source, tmp_path / 'attempts', run_id=7, attempt=1)
    workspace = Path(result['workspace_path'])
    assert result['status'] == 'staged_waiting_for_repair_adapter'
    assert (workspace / 'generated/src/sample.py').read_text() == original.read_text()
    assert not (workspace / 'ignored.bin').exists()
    manifest = json.loads((workspace / 'repair_manifest.json').read_text())
    assert manifest['source_modified'] is False
    assert manifest['code_executed'] is False
    assert any(item['path'] == 'generated/src/sample.py' and item['sha256'] for item in manifest['files'])
    assert original.read_text() == 'print("hello")\n'


def test_rejects_existing_attempt_workspace(tmp_path):
    source = tmp_path / 'source'; source.mkdir()
    (source / 'WORK_PACKAGE.md').write_text('brief')
    attempts = tmp_path / 'attempts'
    stage_repair_attempt(source, attempts, run_id=1, attempt=1)
    with pytest.raises(FileExistsError):
        stage_repair_attempt(source, attempts, run_id=1, attempt=1)


def test_rejects_invalid_attempt_number(tmp_path):
    source = tmp_path / 'source'; source.mkdir()
    (source / 'WORK_PACKAGE.md').write_text('brief')
    with pytest.raises(ValueError):
        stage_repair_attempt(source, tmp_path / 'attempts', run_id=1, attempt=6)


def test_rejects_symlink(tmp_path):
    source = tmp_path / 'source'; source.mkdir()
    outside = tmp_path / 'outside.txt'; outside.write_text('secret')
    (source / 'WORK_PACKAGE.md').symlink_to(outside)
    with pytest.raises(ValueError, match='symlink'):
        stage_repair_attempt(source, tmp_path / 'attempts', run_id=1, attempt=1)


def test_rejects_oversized_file_and_cleans_partial_workspace(tmp_path):
    source = tmp_path / 'source'; source.mkdir()
    (source / 'WORK_PACKAGE.md').write_bytes(b'x' * 1_000_001)
    attempts = tmp_path / 'attempts'
    with pytest.raises(ValueError, match='size limit'):
        stage_repair_attempt(source, attempts, run_id=1, attempt=1)
    assert not (attempts / 'run-1' / 'attempt-1').exists()
