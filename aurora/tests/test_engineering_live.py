"""REAL-PROVIDER tests. Every test here is SKIPPED unless explicitly enabled; every other test uses mocked providers.
Synthetic data only (a generated demo repository and a generic public question).

1. Engineering analysis on a LOCAL model (private repository context never leaves the host):
     AURORA_IT_LOCAL_AI=1, AURORA_IT_LOCAL_AI_BASE_URL (loopback, default http://127.0.0.1:11434/v1),
     AURORA_IT_LOCAL_AI_MODEL (default qwen2.5-coder:1.5b). Slow on modest hardware.
2. Public knowledge query to an EXTERNAL provider through the Egress Firewall (generic question only):
     AURORA_IT_EXTERNAL=1, AURORA_IT_EXTERNAL_PROVIDER (openai | gemini | groq | openrouter),
     AURORA_IT_EXTERNAL_MODEL, AURORA_IT_EXTERNAL_KEY_FILE=<file containing only the API key>.
     Makes real, possibly billable requests. The key is read from the file and never printed.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

_LOCAL_ON = os.environ.get("AURORA_IT_LOCAL_AI") == "1"
_LOCAL_URL = os.environ.get("AURORA_IT_LOCAL_AI_BASE_URL", "http://127.0.0.1:11434/v1")
_LOCAL_MODEL = os.environ.get("AURORA_IT_LOCAL_AI_MODEL", "qwen2.5-coder:1.5b")
_EXT_ON = os.environ.get("AURORA_IT_EXTERNAL") == "1"
_EXT_PROVIDER = os.environ.get("AURORA_IT_EXTERNAL_PROVIDER", "")
_EXT_MODEL = os.environ.get("AURORA_IT_EXTERNAL_MODEL", "")
_EXT_KEY_FILE = os.environ.get("AURORA_IT_EXTERNAL_KEY_FILE", "")


@pytest.mark.skipif(not _LOCAL_ON, reason="live local-model test disabled (set AURORA_IT_LOCAL_AI=1)")
def test_live_local_interpret_and_plan_through_gateway(tmp_path):
    from aurora.ai_gateway.contracts import CAP_STRUCTURED, CAP_TEXT, ModelDescriptor
    from aurora.ai_gateway.ports import InMemoryTaskResolver
    from aurora.ai_gateway.providers.local_adapter import LocalOpenAICompatibleAdapter
    from aurora.ai_gateway.purposes import PurposeSpec
    from aurora.engineering.agent import (AGENT_ID, PURPOSE, AgentRunContext, EngineeringIntelligenceAgent,
                                          build_manifest, parse_inspection_requests)
    from aurora.engineering.inspection import ContextCollector, InspectionPolicy
    from aurora.engineering.plan_validation import validate_plan
    from aurora.engineering.repository import LocalDirectoryProvider
    from aurora.retrieval import Classification
    from test_ai_gateway_pipeline import build, policy
    from test_engineering_repository import make_repo

    adapter = LocalOpenAICompatibleAdapter(
        [ModelDescriptor("local", _LOCAL_MODEL, None, "local", frozenset({CAP_TEXT, CAP_STRUCTURED}), 32768, 4096)],
        base_url=_LOCAL_URL)
    env = build([adapter], pol=policy(external_enabled=False, allowed_providers=(), allowed_purposes=()),
                manifest_lookup=lambda a, v: build_manifest() if (a, v) == (AGENT_ID, "1.0.0") else None,
                tasks=InMemoryTaskResolver({"t1": {7}}),
                purposes={PURPOSE: PurposeSpec(frozenset({CAP_TEXT, CAP_STRUCTURED}), 4096, task_scoped=True)})
    root, _ = make_repo(tmp_path)
    col = ContextCollector(LocalDirectoryProvider(root, "repos/app"), InspectionPolicy())
    col.baseline()
    ctx = AgentRunContext("t1", 7, "live-exec", "live-trace", "Add a /health endpoint to src/app.py and a test for it.",
                          Classification.INTERNAL, "user:1")
    agent = EngineeringIntelligenceAgent(env.gw, timeout_seconds=300)
    interp = agent.interpret(ctx, {"name": "app"})
    calls, _ = parse_inspection_requests(interp)
    for c in calls:
        col.run(c)
    plan = agent.plan(ctx, interp, col)
    rep = validate_plan(plan, expected_tenant="t1", expected_task_id=7, plan_tenant="t1", plan_task_id=7,
                        known_evidence_ids=set(col.evidence))
    assert plan["provenance"]["provider"] == "local" and plan["steps"]
    print("live local validation:", rep.valid, [i.code for i in rep.issues])


@pytest.mark.skipif(not (_EXT_ON and _EXT_PROVIDER and _EXT_MODEL and _EXT_KEY_FILE and Path(_EXT_KEY_FILE).is_file()),
                    reason="live external public-knowledge test disabled (set AURORA_IT_EXTERNAL=1 and the "
                           "AURORA_IT_EXTERNAL_PROVIDER/MODEL/KEY_FILE variables)")
def test_live_external_public_query_through_egress_firewall():
    from aurora.ai_gateway.contracts import CAP_TEXT, GatewayDenied, Message, ModelDescriptor, Principal
    from aurora.ai_gateway.egress import EgressFirewall, EgressPolicy, OutboundPublicQuery, build_public_request
    from aurora.ai_gateway.gateway import GATEWAY_PRINCIPAL
    from aurora.ai_gateway.providers import hosted
    from aurora.ai_gateway.providers.openai_adapter import OpenAIAdapter
    from aurora.retrieval import Classification
    from aurora.trust_deploy import InMemorySecretStore
    from test_ai_gateway_pipeline import build, pk_policy, req

    classes = {"openai": OpenAIAdapter, "gemini": hosted.GeminiAdapter, "groq": hosted.GroqAdapter,
               "openrouter": hosted.OpenRouterAdapter}
    adapter = classes[_EXT_PROVIDER]([ModelDescriptor(_EXT_PROVIDER, _EXT_MODEL, None, "external",
                                                      frozenset({CAP_TEXT}), None, 1024)])
    key = Path(_EXT_KEY_FILE).read_text(encoding="utf-8").strip()
    env = build([adapter], pol=pk_policy(allowed_providers=(_EXT_PROVIDER,)),
                egress_firewall=EgressFirewall(EgressPolicy(enabled=True, allowed_providers=(_EXT_PROVIDER,),
                                                            private_terms=("aurora", "godeep"))))
    env.secrets = InMemorySecretStore({f"ai/providers/{_EXT_PROVIDER}/api_key": key},
                                      {GATEWAY_PRINCIPAL: ("ai/providers/",)})
    env.gw._secrets = env.secrets
    principal = Principal("user", "alice", "t1")

    # a private request carrying source code is refused BEFORE any provider call
    private = req(purpose="public_knowledge", egress_category="best_practices", declared_classification=Classification.PUBLIC,
                  messages=(Message("user", "Fix def verify_token(t): return t == SECRET in our aurora auth service", False),))
    with pytest.raises(GatewayDenied) as e:
        env.gw.infer(private)
    assert e.value.code == "egress_denied", e.value.code

    # a generic public question passes the firewall and reaches the external provider
    q = OutboundPublicQuery("best_practices", "How does exponential backoff with jitter work for HTTP retries?")
    res = env.gw.infer(build_public_request(principal, "t1", q, max_output_tokens=300, timeout_seconds=60))
    assert res.text.strip()
    assert res.provenance["egress"]["decision"] == "allowed"
    assert res.provenance["untrusted_external"] is True
    print("live external public query:", _EXT_PROVIDER, res.provenance.get("model"), len(res.text), "chars")
