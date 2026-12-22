"""Phase 1: external AI calls are hard fail-closed (codegen + repair provider)."""
import logging
import sys
from types import SimpleNamespace

import pytest

from app import ai_containment, software_codegen
from app import software_repair_provider as repair

DUMMY_KEY = "sk-dummy-containment-key-123456"


@pytest.fixture
def armed(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("external call attempted")
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=boom))
    monkeypatch.setenv("OPENAI_API_KEY", DUMMY_KEY)
    monkeypatch.setenv("OPENAI_MODEL", "dummy-model")
    for mod in (software_codegen, repair):
        monkeypatch.setattr(mod.settings, "openai_api_key", DUMMY_KEY)
        monkeypatch.setattr(mod.settings, "openai_model", "dummy-model")


@pytest.mark.parametrize("purpose", ["", "make_plan", "execute_bulk", "software_codegen", "anything"])
def test_external_ai_never_permitted(armed, purpose):
    assert ai_containment.external_ai_permitted(purpose) is False


def test_exception_type():
    assert issubclass(ai_containment.ExternalAIDisabled, RuntimeError)


def test_codegen_falls_back_without_touching_openai(armed, caplog):
    caplog.set_level(logging.DEBUG)
    project = SimpleNamespace(name="Demo", objective="obj")
    task = SimpleNamespace(id=3, title="T", role="backend", priority="low", description="d")
    source, tests, mode = software_codegen.generate_source(project, task)
    assert mode == "deterministic_scaffold_external_ai_disabled"
    assert "scaffold_only" in source and "from task_3 import" in tests
    assert DUMMY_KEY not in caplog.text
    assert all(DUMMY_KEY not in r.getMessage() for r in caplog.records)


def test_repair_provider_is_none_without_touching_openai(armed, caplog):
    caplog.set_level(logging.DEBUG)
    assert repair.create_openai_repair_provider() is None
    assert repair.create_openai_repair_provider(model="explicit-model") is None
    assert DUMMY_KEY not in caplog.text
