import ast
import json
from types import SimpleNamespace

from aurora.ai_gateway.contracts import AIResult, GatewayDenied

from app import software_codegen


def test_deterministic_scaffold_is_valid_python():
    source, tests = software_codegen.deterministic_scaffold(7, "Example task", "backend")
    ast.parse(source)
    ast.parse(tests)
    assert "scaffold_only" in source
    assert "from task_7 import task_context" in tests


def _fake_gateway(result=None, denial=None):
    class GW:
        calls = []

        def infer(self, req, **kw):
            GW.calls.append(req)
            if denial is not None:
                raise GatewayDenied(denial, "x", request_id=req.request_id)
            return AIResult(req.request_id, json.dumps(result), result, (), {
                "request_id": req.request_id, "provider": "openai", "model": "m1", "purpose": req.purpose,
                "usage": {"input_tokens": 5, "output_tokens": 7, "source": "provider"},
                "classification": {"effective": "INTERNAL"}})
    GW.calls = []
    return GW()


PROJECT = SimpleNamespace(name="Demo", objective="Make a demo", company_id=4)
TASK = SimpleNamespace(id=9, title="Implement a helper", role="backend", priority="medium", description="Add helper")


def test_generator_without_tenant_context_is_a_scaffold():
    source, tests, mode = software_codegen.generate_source(SimpleNamespace(name="Demo", objective="x"), TASK)
    ast.parse(source)
    ast.parse(tests)
    assert mode == "deterministic_scaffold_no_tenant_context"


def test_generator_denied_by_gateway_falls_back_to_scaffold():
    gw = _fake_gateway(denial="no_authorized_provider")
    source, tests, mode = software_codegen.generate_source(PROJECT, TASK, gateway=gw)
    ast.parse(source)
    ast.parse(tests)
    assert mode == "deterministic_scaffold_ai_not_authorized"
    req = gw.calls[0]
    assert (req.purpose, req.tenant_id, req.principal.ref) == ("software_codegen", "4", "service:software-worker")
    assert req.principal.tenant_id == "4" and req.declared_classification.name == "INTERNAL"
    assert all(not m.trusted for m in req.messages if m.role == "user")           # project/task text is untrusted


def test_generator_provider_error_label():
    assert software_codegen.generate_source(PROJECT, TASK, gateway=_fake_gateway(denial="provider_error"))[2] \
        == "deterministic_scaffold_provider_error"


def test_generator_success_records_provenance_and_validates_syntax():
    gw = _fake_gateway({"source": "X = 1\n", "tests": "def test_x():\n    assert True\n"})
    source, tests, mode, prov = software_codegen.generate_source_ex(PROJECT, TASK, gateway=gw)
    assert (source, mode) == ("X = 1\n", "model_generated_static_syntax_validated")
    assert prov["request_id"] and prov["provider"] == "openai" and prov["model"] == "m1" and prov["usage"]["input_tokens"] == 5


def test_generator_rejects_invalid_python_from_the_model():
    gw = _fake_gateway({"source": "def broken(:\n", "tests": "x = 1\n"})
    source, tests, mode, prov = software_codegen.generate_source_ex(PROJECT, TASK, gateway=gw)
    assert mode == "deterministic_scaffold_model_output_invalid" and prov is None and "scaffold_only" in source
