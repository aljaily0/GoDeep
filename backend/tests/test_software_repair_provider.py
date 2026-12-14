import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import software_repair_provider as provider_module


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path / "staged"
    (root / "generated" / "src").mkdir(parents=True)
    (root / "generated" / "tests").mkdir(parents=True)
    (root / "generated" / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "generated" / "tests" / "test_app.py").write_text("def test_value(): assert True\n", encoding="utf-8")
    return root


def _mock_openai(monkeypatch, content: str):
    class FakeClient:
        def __init__(self, **kwargs):
            assert kwargs["max_retries"] == 0
        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
    class FakeOpenAI:
        def __new__(cls, **kwargs):
            return FakeClient(**kwargs)
    monkeypatch.setitem(__import__("sys").modules, "openai", SimpleNamespace(OpenAI=FakeOpenAI))


def test_provider_returns_only_allowlisted_existing_file_patch(tmp_path, monkeypatch):
    root = _workspace(tmp_path)
    _mock_openai(monkeypatch, json.dumps({"changes": [{"path": "generated/src/app.py", "content": "VALUE = 2\n"}]}))
    monkeypatch.setattr(provider_module.settings, "openai_api_key", "test-key")
    monkeypatch.setattr(provider_module.settings, "openai_model", "test-model")
    callback = provider_module.create_openai_repair_provider()
    result = callback({"status": "failed", "tests_executed": True}, 1, root)
    assert result == {"changes": [{"path": "generated/src/app.py", "content": "VALUE = 2\n"}]}
    assert (root / "generated/src/app.py").read_text() == "VALUE = 1\n"


@pytest.mark.parametrize("path", ["../../.env", "/tmp/x.py", "generated/src/new.py", "backend/app/api.py"])
def test_provider_rejects_unlisted_or_unsafe_paths(tmp_path, monkeypatch, path):
    root = _workspace(tmp_path)
    _mock_openai(monkeypatch, json.dumps({"changes": [{"path": path, "content": "VALUE = 2\n"}]}))
    monkeypatch.setattr(provider_module.settings, "openai_api_key", "test-key")
    monkeypatch.setattr(provider_module.settings, "openai_model", "test-model")
    callback = provider_module.create_openai_repair_provider()
    assert callback({"status": "failed"}, 1, root) is None


def test_provider_stops_on_empty_response(tmp_path, monkeypatch):
    root = _workspace(tmp_path)
    _mock_openai(monkeypatch, '{"changes": []}')
    monkeypatch.setattr(provider_module.settings, "openai_api_key", "test-key")
    monkeypatch.setattr(provider_module.settings, "openai_model", "test-model")
    assert provider_module.create_openai_repair_provider()({"status": "failed"}, 1, root) is None


def test_provider_requires_configuration(monkeypatch):
    monkeypatch.setattr(provider_module.settings, "openai_api_key", "")
    monkeypatch.setattr(provider_module.settings, "openai_model", "")
    with pytest.raises(RuntimeError):
        provider_module.create_openai_repair_provider()
