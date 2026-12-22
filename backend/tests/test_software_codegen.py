import ast
from types import SimpleNamespace

from app import software_codegen


def test_deterministic_scaffold_is_valid_python():
    source, tests = software_codegen.deterministic_scaffold(7, "Example task", "backend")
    ast.parse(source)
    ast.parse(tests)
    assert "scaffold_only" in source
    assert "from task_7 import task_context" in tests


def test_generator_uses_local_fallback_without_credentials(monkeypatch):
    monkeypatch.setattr(software_codegen.settings, "openai_api_key", "")
    monkeypatch.setattr(software_codegen.settings, "openai_model", "")
    project = SimpleNamespace(name="Demo", objective="Make a demo")
    task = SimpleNamespace(id=9, title="Implement a helper", role="backend", priority="medium", description="Add helper")
    source, tests, mode = software_codegen.generate_source(project, task)
    ast.parse(source)
    ast.parse(tests)
    # Phase 1: containment is checked first, so the label is the containment one even
    # without credentials (was deterministic_fallback_no_model_configured).
    assert mode == "deterministic_scaffold_external_ai_disabled"


def test_generator_is_contained_even_with_credentials(monkeypatch):
    # Phase 1: external AI is contained, so configured credentials no longer enable the
    # model path; the result is an honestly labelled deterministic scaffold.
    monkeypatch.setattr(software_codegen.settings, "openai_api_key", "dummy-key")
    monkeypatch.setattr(software_codegen.settings, "openai_model", "dummy-model")
    project = SimpleNamespace(name="Demo", objective="Make a demo")
    task = SimpleNamespace(id=9, title="Implement a helper", role="backend", priority="medium", description="Add helper")
    _, _, mode = software_codegen.generate_source(project, task)
    assert mode == "deterministic_scaffold_external_ai_disabled"
