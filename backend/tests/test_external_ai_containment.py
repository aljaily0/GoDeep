"""Phase 2: the external-AI containment of Phase 1 is replaced by the AI Gateway default posture.

Nothing is reachable by default: a provider is registered only when explicitly configured (AURORA_AI_PROVIDERS + models);
an API key in the environment never enables anything; with no provider every external request is denied
(`no_authorized_provider`) and the callers fall back safely (codegen scaffold, local plan) with accurate labels.
"""
import ast
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from aurora.ai_gateway.gateway import AIGateway
from aurora.ai_gateway.ports import (InMemoryAuditSink, InMemoryBudgetLedger, InMemoryPolicyStore, InMemoryTaskResolver,
                                     InMemoryUsageSink)
from aurora.trust_deploy import InMemorySecretStore

from app import ai_gateway_service as svc
from app import software_codegen
from app import software_repair_provider as repair
from app.config import ai_gateway_config_problems, settings, validate_production_settings

DUMMY_KEY = "sk-dummy-containment-key-123456"
REPO = Path(__file__).resolve().parents[2]


class _NoKill:
    def is_global(self):
        return False

    def is_tenant(self, tenant_id):
        return False


def _empty_gateway():
    """A real gateway with in-memory ports and ZERO providers (what the backend builds by default)."""
    usage, audit = InMemoryUsageSink(), InMemoryAuditSink()
    gw = AIGateway({}, policy_store=InMemoryPolicyStore(), kill_switch=_NoKill(), budget=InMemoryBudgetLedger(),
                   usage_sink=usage, audit_sink=audit, secret_store=InMemorySecretStore({}, {}),
                   task_resolver=InMemoryTaskResolver(), purposes=svc.PURPOSES)
    return gw, usage, audit


@pytest.fixture
def armed(monkeypatch):
    constructed = []

    def boom(*a, **k):
        constructed.append(1)
        raise AssertionError("external call attempted")
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=boom))
    monkeypatch.setenv("OPENAI_API_KEY", DUMMY_KEY)
    monkeypatch.setenv("OPENAI_MODEL", "dummy-model")
    monkeypatch.setattr(settings, "openai_api_key", DUMMY_KEY)
    monkeypatch.setattr(settings, "openai_model", "dummy-model")
    monkeypatch.setattr(settings, "aurora_ai_providers", "")
    monkeypatch.setattr(settings, "aurora_openai_models", "")
    return constructed


def test_ai_containment_module_is_gone():
    assert not (REPO / "backend" / "app" / "ai_containment.py").exists()


def test_api_key_alone_registers_no_provider(armed, monkeypatch):
    assert svc.build_providers(settings) == {}
    monkeypatch.setattr(settings, "aurora_ai_env_secrets", True)          # even with the dev secret store enabled
    assert svc.build_providers(settings) == {}
    gw = svc.build_gateway(None, config=settings)
    assert gw.describe_providers() == {}
    assert armed == []


def test_provider_listed_without_models_is_invalid_and_fails_closed(armed, monkeypatch):
    monkeypatch.setattr(settings, "aurora_ai_providers", "openai")
    problems = ai_gateway_config_problems(settings)
    assert any("AURORA_OPENAI_MODELS" in p for p in problems)
    assert DUMMY_KEY not in " ".join(problems)
    assert svc.build_gateway(None, config=settings).describe_providers() == {}    # invalid config => no providers


def test_codegen_falls_back_without_touching_openai(armed, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    gw, usage, audit = _empty_gateway()
    project = SimpleNamespace(name="Demo", objective="obj", company_id=7)
    task = SimpleNamespace(id=3, title="T", role="backend", priority="low", description="d")
    source, tests, mode = software_codegen.generate_source(project, task, gateway=gw)
    assert mode == "deterministic_scaffold_ai_not_authorized"
    assert "scaffold_only" in source and "from task_3 import" in tests
    assert armed == []
    assert DUMMY_KEY not in caplog.text and all(DUMMY_KEY not in r.getMessage() for r in caplog.records)
    # the refusal itself is evidenced (usage + audit), metadata only
    assert [r.code for r in usage.records] == ["no_authorized_provider"] and audit.records[0].outcome == "denied"
    assert usage.records[0].principal == "service:software-worker" and usage.records[0].purpose == "software_codegen"


def test_codegen_without_tenant_context_is_a_scaffold_and_never_calls_the_gateway(armed):
    class Boom:
        def infer(self, *a, **k):
            raise AssertionError("gateway must not be called without a tenant")
    project = SimpleNamespace(name="Demo", objective="obj")
    task = SimpleNamespace(id=3, title="T", role="backend", priority="low", description="d")
    assert software_codegen.generate_source(project, task, gateway=Boom())[2] == "deterministic_scaffold_no_tenant_context"


def test_repair_provider_is_none_without_an_explicit_gateway(armed, caplog):
    caplog.set_level(logging.DEBUG)
    assert repair.create_openai_repair_provider() is None
    assert repair.create_openai_repair_provider(gateway=_empty_gateway()[0]) is None      # no tenant
    assert repair.create_openai_repair_provider(tenant_id=1) is None                        # no gateway
    assert armed == [] and DUMMY_KEY not in caplog.text


def test_repair_callback_is_denied_by_default_even_with_a_gateway(armed, tmp_path):
    gw, usage, _ = _empty_gateway()
    root = tmp_path / "staged"
    (root / "generated" / "src").mkdir(parents=True)
    (root / "generated" / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    cb = repair.create_openai_repair_provider(gateway=gw, tenant_id=5)
    assert callable(cb)
    assert cb({"status": "failed"}, 1, root) is None                                         # gateway refuses: no policy
    assert [(r.purpose, r.code) for r in usage.records] == [("software_repair", "no_authorized_provider")]
    assert (root / "generated" / "src" / "app.py").read_text() == "VALUE = 1\n"


def test_env_secret_store_is_development_only(monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", DUMMY_KEY)
    store = svc.EnvSecretStore()
    assert store.get("ai/providers/openai/api_key", principal="service:ai-gateway").reveal() == DUMMY_KEY
    for path, principal in (("ai/providers/openai/api_key", "user:1"), ("ai/other", "service:ai-gateway"),
                            ("ai/providers/anthropic/api_key", "service:ai-gateway")):
        with pytest.raises(Exception) as ei:
            store.get(path, principal=principal)
        assert DUMMY_KEY not in str(ei.value)
    assert DUMMY_KEY not in repr(store) and DUMMY_KEY not in repr(store.get("ai/providers/openai/api_key", principal="service:ai-gateway"))
    # not enabled unless explicitly opted in, and never in production
    cfg = SimpleNamespace(**{**settings.model_dump(), "aurora_vault_url": "", "aurora_ai_env_secrets": False})
    assert isinstance(svc.build_secret_store(cfg), svc._NoSecrets)
    cfg = SimpleNamespace(**{**settings.model_dump(), "aurora_vault_url": "", "aurora_ai_env_secrets": True,
                             "environment": "development"})
    assert isinstance(svc.build_secret_store(cfg), svc.EnvSecretStore)
    cfg = SimpleNamespace(**{**settings.model_dump(), "aurora_vault_url": "", "aurora_ai_env_secrets": True,
                             "environment": "production"})
    assert isinstance(svc.build_secret_store(cfg), svc._NoSecrets)


def test_production_validation_rejects_env_secrets_and_requires_vault(monkeypatch):
    base = dict(environment="production", aurora_ai_env_secrets=True)
    problems = ai_gateway_config_problems(settings.model_copy(update=base))
    assert any("not allowed in production" in p for p in problems)
    models = '[{"model_id": "m1", "context_window": 1000, "max_output_tokens": 100}]'
    cfg = settings.model_copy(update=dict(environment="production", aurora_ai_providers="openai",
                                          aurora_openai_models=models, aurora_vault_url=""))
    assert any("AURORA_VAULT_URL" in p for p in ai_gateway_config_problems(cfg))
    ok = cfg.model_copy(update=dict(aurora_vault_url="https://vault.example.com"))
    assert ai_gateway_config_problems(ok) == []
    with pytest.raises(RuntimeError, match="AI gateway configuration"):
        validate_production_settings(settings.model_copy(update=dict(environment="development",
                                                                      aurora_ai_providers="nope")))


def test_model_descriptor_parsing_is_strict():
    good = svc.parse_model_descriptors("openai", '[{"model_id":"m1","context_window":128000,"max_output_tokens":4096,'
                                       '"pricing":{"input_per_mtok":1.0,"output_per_mtok":2.0},'
                                       '"data_handling":{"retention":"30d","training_use":"no"}}]')
    assert good[0].location == "external" and good[0].pricing.output_per_mtok == 2.0
    for bad in ("not json", "[]", '[{"model_id":"bad id"}]', '[{"model_id":"m","capabilities":["x"]}]',
                '[{"model_id":"m","pricing":{"input_per_mtok":-1}}]', '[{"model_id":"m"},{"model_id":"m"}]',
                '[{"model_id":"m","api_key":"sk-leak"}]'):
        with pytest.raises(svc.ModelConfigError) as ei:
            svc.parse_model_descriptors("openai", bad)
        assert "sk-leak" not in str(ei.value)


def _imports_openai(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(a.name.split(".")[0] == "openai" for a in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "openai":
            return True
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "__import__" and node.args \
                and isinstance(node.args[0], ast.Constant) and node.args[0].value == "openai":
            return True
    return False


def test_only_the_openai_adapter_imports_the_sdk():
    roots = [REPO / "backend" / "app", REPO / "aurora" / "aurora"]
    offenders = [str(p.relative_to(REPO)).replace("\\", "/") for r in roots for p in r.rglob("*.py")
                 if _imports_openai(p)]
    assert offenders == ["aurora/aurora/ai_gateway/providers/openai_adapter.py"]


@pytest.mark.parametrize("url,ok", [("https://api.example.com/v1", True), ("http://127.0.0.1:8080/v1", True),
                                    ("http://localhost:11434/v1", True), ("http://api.example.com/v1", False),
                                    ("http://10.0.0.5/v1", False), ("ftp://x/v1", False), ("https://", False)])
def test_openai_base_url_requires_https_except_loopback(url, ok):
    """QA M5: the API key and tenant data never travel over plain http except to a loopback endpoint."""
    models = '[{"model_id": "m1", "context_window": 1000, "max_output_tokens": 100}]'
    problems = ai_gateway_config_problems(settings.model_copy(update=dict(
        aurora_ai_providers="openai", aurora_openai_models=models, aurora_openai_base_url=url)))
    assert (not any("AURORA_OPENAI_BASE_URL" in p for p in problems)) is ok
