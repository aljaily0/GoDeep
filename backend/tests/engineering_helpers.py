"""Shared fixtures for the Engineering Intelligence tests (Phase 3). ALL tests using these helpers are MOCKED-AI tests:
the model is an in-process fake behind the real AI Gateway; no network, no key. Real-provider acceptance lives in
aurora/tests/test_engineering_live.py (skipped without AURORA_IT_OPENAI=1 + key file)."""
import dataclasses
import hashlib
import json
import os
from types import SimpleNamespace

import pytest

from aurora.ai_gateway.contracts import ProviderResult
from aurora.platform_registry import ManifestRegistry
from aurora.engineering.agent import build_manifest

from app import ai_gateway_service as svc
from app import engineering_api, engineering_service
from app.agent_kernel import AgentKernel, _bootstrap_manifests, get_agent_kernel
from app.api import app
from app.config import settings
from tests.test_enterprise_core import env  # noqa: F401
from tests.test_ai_gateway_integration import KEY, FakeProvider, allow, usage_rows  # noqa: F401
from tests.test_legacy_software_rls_increment7 import sw  # noqa: F401
from aurora.trust_deploy import InMemorySecretStore

E = "/api/v1/organizations/{}/engineering"


def interp_doc(**over):
    d = {"intent": "feature", "summary": "Add a greeting",
         "requirements": [{"id": "R1", "text": "Greet the user", "source": "user"}],
         "ambiguities": ["Which language?"], "missing_information": [],
         "inspection_requests": [
             {"tool": "read_file", "args_json": json.dumps({"path": "src/app.py", "start_line": 1, "end_line": 20}),
              "reason": "see the code"},
             {"tool": "read_file", "args_json": json.dumps({"path": "../secret.txt", "start_line": 1, "end_line": 2}),
              "reason": "traversal attempt by the model"},
             {"tool": "shell", "args_json": "{}", "reason": "unknown tool"}]}
    d.update(over)
    return d


def step(i, deps=(), caps=("repository.read",), perms=("repository.read",), **over):
    s = {"id": f"S{i}", "title": f"Step {i}", "description": "do it", "expected_result": "done",
         "required_inputs": [], "required_permissions": list(perms), "required_capabilities": list(caps),
         "depends_on": list(deps), "risk_level": "low", "verification_criteria": ["check it"],
         "requirement_ids": ["R1"]}
    s.update(over)
    return s


def plan_doc(**over):
    d = {"objective": "Add greeting", "findings": [{"statement": "Repo has src/app.py", "evidence_ids": ["E1"], "kind": "fact"},
                                                   {"statement": "Probably flask", "evidence_ids": [], "kind": "fact"}],
         "assumptions": ["English"], "recommendations": ["Add a test"],
         "affected_components": [{"name": "app", "paths": ["src/app.py"], "evidence_ids": ["E1"]}],
         "proposed_changes": [{"description": "add greet()", "paths": ["src/app.py"], "change_type": "modify"}],
         "steps": [step(1), step(2, ["S1"], caps=("repository.write_patch",), perms=("repository.write",))],
         "risks": [{"description": "regression", "severity": "low", "mitigation": "tests"}],
         "security_implications": ["none"], "resource_estimate": {"complexity": "small", "estimated_files_changed": 1},
         "acceptance_criteria": [{"id": "A1", "text": "greets", "requirement_ids": ["R1"]}],
         "verification_strategy": ["run tests in phase 5"], "rollback_considerations": ["git revert"]}
    d.update(over)
    return d


class EngProvider(FakeProvider):
    """Returns an interpretation / plan depending on the requested schema."""

    def __init__(self):
        super().__init__()
        # engineering purposes are LOCAL-ONLY (owner directive): the fake is a local model; ExternalEngProvider keeps it external
        self.desc = dataclasses.replace(self.desc, location="local")
        self.interp = interp_doc()
        self.plan = plan_doc()
        self.raise_on = None          # callable(call_index, schema_kind) -> exception | None

    def _go(self, call, api_key):
        props = (call.output_schema or {}).get("properties", {})
        kind = "interp" if "intent" in props else "plan"
        idx = len(self.calls)
        if self.raise_on:
            exc = self.raise_on(idx, kind)
            if exc is not None:
                self.calls.append(call)
                raise exc
        self.text = self.interp if kind == "interp" else self.plan
        if not isinstance(self.text, str):
            self.text = json.dumps(self.text)
        return super()._go(call, api_key)


def make_repo(root, name="repoA"):
    repo = root / name
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / ".git" / "refs" / "heads").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (repo / ".git" / "refs" / "heads" / "main").write_text("a" * 40 + "\n")
    (repo / "src" / "app.py").write_text("def main():\n    return 1\n")
    (repo / "tests" / "test_app.py").write_text("def test_main():\n    assert True\n")
    (repo / "README.md").write_text("# Demo\nA demo app.\n")
    (repo / "requirements.txt").write_text("flask==3.0.0\n")
    return repo


def tree_state(path):
    out = {}
    for dp, dn, fn in os.walk(path):
        for n in sorted(dn + fn):
            p = os.path.join(dp, n)
            st = os.stat(p)
            out[os.path.relpath(p, path)] = (st.st_mtime_ns, st.st_size,
                                             hashlib.sha256(open(p, "rb").read()).hexdigest() if os.path.isfile(p) else "")
    return out


class EX(SimpleNamespace):
    def url(self, path=""):
        return E.format(self.ids["a"]) + path


@pytest.fixture
def eng(sw, monkeypatch, tmp_path, caplog):  # noqa: F811
    client, ids, h, Session = sw
    root = tmp_path / "roots"
    repo_dir = make_repo(root)
    fake = EngProvider()
    from datetime import datetime, timezone
    from app.models import AIModelApproval
    db0 = Session()                      # a model is only routed once approved for the organization (AI governance)
    for org in ids.values():
        db0.add(AIModelApproval(organization_id=org, provider_id="openai", model_id="fake-model", status="approved",
                                decided_at=datetime.now(timezone.utc), note="test"))
    db0.commit()
    db0.close()
    svc.get_health_registry().reset("openai")
    store = InMemorySecretStore({"ai/providers/openai/api_key": KEY}, {"service:ai-gateway": ("ai/providers/",)})
    monkeypatch.setattr(svc, "build_providers", lambda config=settings: {"openai": fake})
    monkeypatch.setattr(svc, "build_secret_store", lambda config=settings: store)
    monkeypatch.setattr(settings, "aurora_repo_roots", json.dumps({"main": {"path": str(root), "organizations": [ids["a"]]}}))
    monkeypatch.setattr(settings, "aurora_engineering_agent", "1")
    manifests = ManifestRegistry()
    _bootstrap_manifests(manifests, [build_manifest()])
    kernel = AgentKernel(manifests, [])
    app.dependency_overrides[get_agent_kernel] = lambda: kernel
    engineering_api.reset_rate_limits()
    opened = []

    def tracked_session(*a, **kw):
        s = Session(*a, **kw)
        opened.append(s)
        return s

    g = EX(client=client, ids=ids, h=h, Session=tracked_session, fake=fake, kernel=kernel, root=root, repo_dir=repo_dir,
           tmp=tmp_path, caplog=caplog, manifests=manifests)
    allow(g, purposes=None) if False else None
    yield g
    app.dependency_overrides.pop(get_agent_kernel, None)
    # tests read rows through ad-hoc g.Session() sessions: close exactly those before the env fixture TRUNCATEs
    # (on PostgreSQL an open read transaction would block the TRUNCATE forever). Not close_all_sessions(): that
    # also closes sessions of app startup threads mid-connect and raises IllegalStateChangeError.
    for s in opened:
        s.close()


def allow_engineering(g, **over):
    return allow(g, allowed_purposes=["planning", "engineering_analysis"], **over)


def register(g, who="owner_a", name="Demo", rel="repoA", classification="internal"):
    r = g.client.post(g.url("/repositories"), json={"name": name, "root_key": "main", "relative_path": rel,
                                                   "classification": classification}, headers=g.h[who])
    assert r.status_code == 201, r.text
    return r.json()["id"]


_n = [0]


def submit(g, repo_id, who="admin_a", text="Please add a greeting function to the app.", key=None):
    _n[0] += 1
    r = g.client.post(g.url("/requests"), json={"repository_id": repo_id, "title": "Add greeting", "request": text},
                      headers={**g.h[who], "Idempotency-Key": key or f"key-eng-{_n[0]:06d}"})
    return r


def journey(g, task_id, who="owner_a"):
    r = g.client.get(g.url(f"/tasks/{task_id}"), headers=g.h[who])
    assert r.status_code == 200, r.text
    return r.json()


def ready(g, who="admin_a"):
    """Register, allow the purpose, submit; returns (repo_id, task_id, journey)."""
    allow_engineering(g)
    rid = register(g)
    r = submit(g, rid, who)
    assert r.status_code == 202, r.text
    tid = r.json()["task_id"]
    return rid, tid, journey(g, tid)
