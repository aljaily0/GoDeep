"""Phase 6 baseline fix: every long engineering activity's lease outlives its own worst-case run time, so the recovery
worker can never take over (and re-run) an activity that is still running. Short activities keep the default lease."""
from types import SimpleNamespace

import pytest

from aurora.ai_gateway.gateway import MAX_RETRIES, MAX_RETRY_DELAY
from aurora.engineering.execution import PROFILES

from app import engineering_execution_service as exe
from app import engineering_service as svc
from app.config import settings


def cfg(**over):
    base = {"aurora_ai_providers": settings.aurora_ai_providers, "aurora_ai_local_timeout_seconds": 300,
            "aurora_ai_codegen_timeout_seconds": 300}
    return SimpleNamespace(**{**base, **over})


@pytest.mark.parametrize("providers", ["", "local", "local,gemini,groq"])
@pytest.mark.parametrize("codegen", [30, 300, 600])
def test_leases_exceed_the_worst_case_of_each_long_activity(providers, codegen):
    c = cfg(aurora_ai_providers=providers, aurora_ai_codegen_timeout_seconds=codegen)
    n = max(1, len([p for p in providers.split(",") if p.strip()]))
    ana, ex = svc.analysis_leases(c), exe.execution_leases(c)
    ai_worst = lambda t: n * (MAX_RETRIES + 1) * (t + MAX_RETRY_DELAY)                      # noqa: E731
    assert ana["eng.interpret"] > ai_worst(300) and ana["eng.plan"] > ai_worst(300)
    assert ex["exe.generate"] > ai_worst(codegen)
    sandbox = max(p.timeout_seconds for p in PROFILES.values())
    assert ex["exe.build_test"] > 2 * sandbox and ex["exe.verify"] > 2 * sandbox             # build + tests
    assert min(list(ana.values()) + list(ex.values())) >= svc.DEFAULT_LEASE_SECONDS


def test_the_engines_apply_the_leases_and_keep_the_default_for_short_activities():
    rt = SimpleNamespace(session_factory=lambda: None, worker_id="w", clock=None, config=settings,
                         kernel_provider=lambda: None, gateway_for_org=lambda org: None)
    a, e = svc.build_engine(rt, 1), exe.build_engine(rt, 1)
    assert a.lease_for("eng.plan") == svc.analysis_leases(settings)["eng.plan"]
    assert e.lease_for("exe.generate") == exe.execution_leases(settings)["exe.generate"]
    assert a.lease_for("eng.persist_plan") == e.lease_for("exe.finalize") == svc.DEFAULT_LEASE_SECONDS
