import json
from pathlib import Path

from app import software_test_runner


def test_runner_fails_closed_without_docker(tmp_path, monkeypatch):
    generated = tmp_path / "generated"
    (generated / "src").mkdir(parents=True)
    (generated / "tests").mkdir(parents=True)
    (generated / "tests" / "test_sample.py").write_text("def test_sample(): assert True\n", encoding="utf-8")
    monkeypatch.setattr(software_test_runner.shutil, "which", lambda _: None)
    report = software_test_runner.run_tests(tmp_path)
    assert report["status"] == "blocked"
    assert report["tests_executed"] is False
    saved = json.loads((tmp_path / "test_result.json").read_text(encoding="utf-8"))
    assert saved["reason"] == "docker_not_installed"


def test_runner_rejects_missing_generated_layout(tmp_path):
    try:
        software_test_runner.run_tests(tmp_path)
    except (FileNotFoundError, ValueError):
        pass
    else:
        raise AssertionError("missing generated layout must be rejected")
