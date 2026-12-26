import json
from pathlib import Path

import pytest

from aurora.ai_gateway.contracts import AIResult, GatewayDenied

from app import software_repair_provider as provider_module


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path / "staged"
    (root / "generated" / "src").mkdir(parents=True)
    (root / "generated" / "tests").mkdir(parents=True)
    (root / "generated" / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "generated" / "tests" / "test_app.py").write_text("def test_value(): assert True\n", encoding="utf-8")
    return root


class FakeGateway:
    """Stands in for the AI Gateway: returns a canned structured result (or a denial) and records the request."""

    def __init__(self, payload=None, denial=None):
        self.payload, self.denial, self.requests = payload, denial, []

    def infer(self, req, **kw):
        self.requests.append(req)
        if self.denial:
            raise GatewayDenied(self.denial, "x", request_id=req.request_id)
        return AIResult(req.request_id, json.dumps(self.payload), self.payload, (), {})


def _make(payload=None, denial=None):
    gw = FakeGateway(payload, denial)
    return gw, provider_module.create_openai_repair_provider(gateway=gw, tenant_id=3)


def test_provider_is_none_without_gateway_even_with_credentials(monkeypatch):
    # Not an active capability in Phase 2: no gateway/tenant => no provider, whatever the environment holds.
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    assert provider_module.create_openai_repair_provider() is None
    assert provider_module.create_openai_repair_provider(gateway=FakeGateway()) is None


def test_provider_returns_only_allowlisted_existing_file_patch(tmp_path):
    root = _workspace(tmp_path)
    gw, callback = _make({"changes": [{"path": "generated/src/app.py", "content": "VALUE = 2\n"}]})
    result = callback({"status": "failed", "tests_executed": True}, 1, root)
    assert result == {"changes": [{"path": "generated/src/app.py", "content": "VALUE = 2\n"}]}
    assert (root / "generated/src/app.py").read_text() == "VALUE = 1\n"
    req = gw.requests[0]
    assert req.purpose == "software_repair" and req.tenant_id == "3" and req.principal.ref == "service:software-repair"
    assert all(not m.trusted for m in req.messages if m.role == "user")


@pytest.mark.parametrize("path", ["../../.env", "/tmp/x.py", "generated/src/new.py", "backend/app/api.py"])
def test_provider_rejects_unlisted_or_unsafe_paths(tmp_path, path):
    root = _workspace(tmp_path)
    _, callback = _make({"changes": [{"path": path, "content": "VALUE = 2\n"}]})
    assert callback({"status": "failed"}, 1, root) is None


def test_provider_stops_on_empty_response(tmp_path):
    root = _workspace(tmp_path)
    _, callback = _make({"changes": []})
    assert callback({"status": "failed"}, 1, root) is None


def test_provider_returns_none_when_the_gateway_denies(tmp_path):
    root = _workspace(tmp_path)
    for code in ("no_authorized_provider", "kill_switch_active", "budget_exceeded", "provider_error"):
        _, callback = _make(denial=code)
        assert callback({"status": "failed"}, 1, root) is None
