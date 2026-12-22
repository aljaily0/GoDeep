"""REAL-PROVIDER test for the Engineering Intelligence Agent. SKIPPED unless explicitly enabled:
  AURORA_IT_OPENAI=1  and  AURORA_IT_OPENAI_KEY_FILE=<file containing only the API key>
Optional: AURORA_IT_OPENAI_MODEL (default gpt-4o-mini). Makes real, billable inference requests through the AI Gateway.
The key is read from the file and never printed. Every other engineering test uses a mocked provider."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

_KEY_FILE = os.environ.get("AURORA_IT_OPENAI_KEY_FILE", "")
pytestmark = pytest.mark.skipif(
    os.environ.get("AURORA_IT_OPENAI") != "1" or not _KEY_FILE or not Path(_KEY_FILE).is_file(),
    reason="live OpenAI test disabled (set AURORA_IT_OPENAI=1 and AURORA_IT_OPENAI_KEY_FILE)")


def test_live_interpret_and_plan_through_gateway(tmp_path):
    from aurora.ai_gateway.contracts import CAP_STRUCTURED, CAP_TEXT, ModelDescriptor
    from aurora.ai_gateway.ports import InMemoryTaskResolver
    from aurora.ai_gateway.providers.openai_adapter import OpenAIAdapter
    from aurora.ai_gateway.purposes import PurposeSpec
    from aurora.engineering.agent import (AGENT_ID, PURPOSE, AgentRunContext, EngineeringIntelligenceAgent,
                                          build_manifest, parse_inspection_requests)
    from aurora.engineering.inspection import ContextCollector, InspectionPolicy
    from aurora.engineering.plan_validation import validate_plan
    from aurora.engineering.repository import LocalDirectoryProvider
    from aurora.retrieval import Classification
    from aurora.trust_deploy import InMemorySecretStore
    from aurora.ai_gateway.gateway import GATEWAY_PRINCIPAL
    from test_ai_gateway_pipeline import build, policy
    from test_engineering_repository import make_repo

    model = os.environ.get("AURORA_IT_OPENAI_MODEL", "gpt-4o-mini")
    key = Path(_KEY_FILE).read_text(encoding="utf-8").strip()
    adapter = OpenAIAdapter([ModelDescriptor("openai", model, None, "external", frozenset({CAP_TEXT, CAP_STRUCTURED}),
                                             None, 4096)])
    env = build([adapter], pol=policy(allowed_providers=("openai",), allowed_purposes=(PURPOSE,)),
                manifest_lookup=lambda a, v: build_manifest() if (a, v) == (AGENT_ID, "1.0.0") else None,
                tasks=InMemoryTaskResolver({"t1": {7}}),
                purposes={PURPOSE: PurposeSpec(frozenset({CAP_TEXT, CAP_STRUCTURED}), 4096, task_scoped=True)})
    env.secrets = InMemorySecretStore({"ai/providers/openai/api_key": key}, {GATEWAY_PRINCIPAL: ("ai/providers/",)})
    env.gw._secrets = env.secrets
    root, _ = make_repo(tmp_path)
    col = ContextCollector(LocalDirectoryProvider(root, "repos/app"), InspectionPolicy())
    col.baseline()
    ctx = AgentRunContext("t1", 7, "live-exec", "live-trace", "Add a /health endpoint to src/app.py and a test for it.",
                          Classification.INTERNAL, "user:1")
    agent = EngineeringIntelligenceAgent(env.gw, timeout_seconds=120)
    interp = agent.interpret(ctx, {"name": "app"})
    calls, _ = parse_inspection_requests(interp)
    for c in calls:
        col.run(c)
    plan = agent.plan(ctx, interp, col)
    rep = validate_plan(plan, expected_tenant="t1", expected_task_id=7, plan_tenant="t1", plan_task_id=7,
                        known_evidence_ids=set(col.evidence))
    assert plan["provenance"]["provider"] == "openai" and plan["steps"]
    print("live validation:", rep.valid, [i.code for i in rep.issues])
