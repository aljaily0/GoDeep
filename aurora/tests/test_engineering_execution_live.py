"""OPT-IN live hardening tests: REAL timeout and cancellation against a REAL local Ollama (never an external provider).

Skipped unless AURORA_IT_LOCAL_AI=1. Same variables as test_engineering_live.py:
  AURORA_IT_LOCAL_AI_BASE_URL (loopback, default http://127.0.0.1:11434/v1), AURORA_IT_LOCAL_AI_MODEL
  (default qwen2.5-coder:1.5b). CPU-only inference is slow; every call here is cut short on purpose.

What is proven (client side): the in-flight HTTP request ends promptly after cancel (its client is closed and the
inference thread terminates), no late result is accepted or stored, no ``aurora-job-*`` container is created after the
cancellation, abandoned inference threads stay bounded, a real timeout fails safely with termination ``timeout`` and the
source repository is byte-identical. What is only OBSERVED, never asserted: whether the Ollama server stops computing
(the latency of a tiny follow-up request is printed).
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import threading
import time
from pathlib import Path

import httpx
import pytest

_ON = os.environ.get("AURORA_IT_LOCAL_AI") == "1"
_URL = os.environ.get("AURORA_IT_LOCAL_AI_BASE_URL", "http://127.0.0.1:11434/v1")
_MODEL = os.environ.get("AURORA_IT_LOCAL_AI_MODEL", "qwen2.5-coder:1.5b")
pytestmark = pytest.mark.skipif(not _ON, reason="live local-model test disabled (set AURORA_IT_LOCAL_AI=1)")

LONG_OBJECTIVE = ("Rewrite app.py as a very long module: add 300 distinct helper functions named f_1 .. f_300, each with a "
                  "ten line docstring explaining it in detail, and keep hello() unchanged.")


def _tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        h.update(p.relative_to(root).as_posix().encode())
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()


def _jobs() -> set[str]:
    try:
        out = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}", "--filter", "name=aurora-job-"],
                             capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return {n for n in out.split() if n.startswith("aurora-job-")}


def _ollama_probe() -> float | None:
    """Seconds a tiny native request takes (observation of server availability). None when unreachable."""
    base = _URL.rsplit("/v1", 1)[0]
    t0 = time.monotonic()
    try:
        with httpx.Client(trust_env=False, timeout=120) as c:
            c.post(base + "/api/generate", json={"model": _MODEL, "prompt": "hi", "stream": False,
                                                 "options": {"num_predict": 1}})
    except httpx.HTTPError:
        return None
    return round(time.monotonic() - t0, 2)


@pytest.fixture
def live(tmp_path):
    from aurora.agent_contract import (AgentCapability, AgentManifest, AutonomyLevel, ExecutionEnvironment,
                                       ModelRequirements, SecurityPolicy)
    from aurora.ai_gateway.contracts import CAP_STRUCTURED, CAP_TEXT, ModelDescriptor
    from aurora.ai_gateway.ports import InMemoryTaskResolver
    from aurora.ai_gateway.providers.local_adapter import LocalOpenAICompatibleAdapter
    from aurora.ai_gateway.purposes import DEFAULT_PURPOSES, PurposeSpec
    from aurora.engineering.execution import (CHANGESET_SCHEMA, CODEGEN_AGENT_ID, CODEGEN_AGENT_VERSION,
                                              GatewayCodingWorker, scope_from_plan)
    from test_ai_gateway_pipeline import build, policy
    from test_engineering_execution_codegen import APP, PLAN, ctx_for

    adapter = LocalOpenAICompatibleAdapter(
        [ModelDescriptor("local", _MODEL, None, "local", frozenset({CAP_TEXT, CAP_STRUCTURED}), 32768, 8192)],
        base_url=_URL)
    clients: list = []
    real_factory = adapter._http_client_factory

    def factory():
        c = real_factory()
        clients.append(c)
        return c
    adapter._http_client_factory = factory
    manifest = AgentManifest(
        id=CODEGEN_AGENT_ID, name="live codegen", version=CODEGEN_AGENT_VERSION, domain="engineering",
        description="live test manifest",
        capabilities=[AgentCapability(name="generate_change_set", description="x", input_schema={"type": "object"},
                                      output_schema=CHANGESET_SCHEMA)],
        tool_permissions=[], execution_environment=ExecutionEnvironment(runtime="python", isolation="process"),
        autonomy_level=AutonomyLevel.L0, max_autonomy_level=AutonomyLevel.L0,
        security_policy=SecurityPolicy(network_access=False, secret_access=False, data_classification="internal"),
        model_requirements=ModelRequirements(required_features=["structured_output"]))
    purposes = {**DEFAULT_PURPOSES,
                "engineering_codegen": PurposeSpec(frozenset({CAP_TEXT, CAP_STRUCTURED}), 8192, task_scoped=True,
                                                   max_timeout_seconds=600.0, retry_on_timeout=False)}
    env = build([adapter], pol=policy(external_enabled=False, allowed_providers=(), allowed_purposes=("engineering_codegen",)),
                manifest_lookup=lambda a, v: manifest if (a, v) == (CODEGEN_AGENT_ID, CODEGEN_AGENT_VERSION) else None,
                tasks=InMemoryTaskResolver({"t1": {7}}), purposes=purposes)
    repo = tmp_path / "src_repo"
    repo.mkdir()
    (repo / "app.py").write_bytes(APP.encode())
    (repo / "other.py").write_bytes(b"z = 1\n")
    plan = dict(PLAN)
    plan["objective"] = LONG_OBJECTIVE

    def worker(*, timeout: float, cancel_after: float | None = None, poll: float = 0.2):
        flag = {"cancelled_at": None, "request_started": None}

        def check() -> bool:
            # the clock starts when the HTTP request is actually in flight (gateway pre-dispatch work can take seconds)
            if cancel_after is None or not clients:
                return False
            flag["request_started"] = flag["request_started"] or time.monotonic()
            if time.monotonic() - flag["request_started"] >= cancel_after:
                flag["cancelled_at"] = flag["cancelled_at"] or time.monotonic()
                return True
            return False
        w = GatewayCodingWorker(env.gw, ctx_for(repo, plan), max_output_tokens=8192, timeout_seconds=timeout,
                                cancel_check=check, poll_seconds=poll)
        return w, flag
    return type("Live", (), {"worker": staticmethod(worker), "clients": clients, "repo": repo, "env": env,
                             "tmp": tmp_path})


def _infer_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "aurora-codegen-infer" and t.is_alive()]


def test_live_cancel_closes_connection_discards_late_result_and_starts_no_container(live):
    from aurora.engineering.execution import ExecutionCancelled, run_checks
    from aurora.engineering.execution.codegen import abandoned_inference_count
    from test_engineering_execution_runner import PLAN as RPLAN, make_proposal, make_ws, FIX, get_profile

    before_repo = _tree_hash(live.repo)
    jobs_before = _jobs()
    baseline = _ollama_probe()                                   # also loads the model
    w, flag = live.worker(timeout=300, cancel_after=5)
    with pytest.raises(ExecutionCancelled):
        w.generate()
    returned = time.monotonic()
    # (a) client side: the call returned promptly after the cancel decision, the HTTP client was closed and the
    #     inference thread ended (the blocking socket read was aborted, it did not wait for the model / the timeout)
    assert flag["cancelled_at"] is not None and returned - flag["cancelled_at"] < 5.0, returned - flag["cancelled_at"]
    assert live.clients and all(c.is_closed for c in live.clients)
    deadline = time.monotonic() + 15
    while _infer_threads() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not _infer_threads(), "the abandoned in-flight request did not end after the client was closed"
    assert abandoned_inference_count() == 0
    # (b) nothing accepted or stored
    assert w.last is None and w.inference["termination"] == "cancelled"
    assert w.inference["duration_ms"] < 60_000
    # observation only (NOT asserted): is the Ollama server free again, or still generating the abandoned request?
    after = _ollama_probe()
    print(f"server-side observation: tiny request baseline={baseline}s after-cancel={after}s")
    # (c) no Docker execution starts after cancellation: the next stage refuses to run while the flag is set
    ws = make_ws(live.tmp)

    def recorder(cmd, timeout):
        raise AssertionError(f"docker must not be invoked after cancellation: {list(cmd)[:3]}")
    with pytest.raises(ExecutionCancelled):
        run_checks(workspace=ws, proposal=make_proposal(ws, FIX), plan_doc=RPLAN, profile=get_profile("python-unittest"),
                   tenant_id="t1", task_id=7, execution_id="live-cancel", cancel_check=lambda: True,
                   command_runner=recorder, static_analysis=False)
    assert _jobs() <= jobs_before                                # no new aurora-job-* container exists
    # (f) the original repository is untouched
    assert _tree_hash(live.repo) == before_repo


def test_live_repeated_cancellations_do_not_accumulate_inference_threads(live):
    from aurora.engineering.execution import ExecutionCancelled
    from aurora.engineering.execution.codegen import MAX_ABANDONED_INFERENCES, abandoned_inference_count

    base_threads = len(_infer_threads())
    before_repo = _tree_hash(live.repo)
    outcomes = []
    for _ in range(5):
        w, _flag = live.worker(timeout=300, cancel_after=3)
        try:
            w.generate()
            outcomes.append("completed")
        except ExecutionCancelled:
            outcomes.append("cancelled")
        except Exception as exc:                                  # noqa: BLE001 - recorded, asserted below
            outcomes.append(getattr(exc, "code", type(exc).__name__))
        assert len(_infer_threads()) - base_threads <= MAX_ABANDONED_INFERENCES
    time.sleep(5)
    print("cancel cycles:", outcomes, "live inference threads:", len(_infer_threads()),
          "abandoned:", abandoned_inference_count())
    assert outcomes.count("cancelled") >= 1
    assert all(o in ("cancelled", "inference_capacity_exceeded") for o in outcomes), outcomes
    assert len(_infer_threads()) - base_threads <= MAX_ABANDONED_INFERENCES
    assert _tree_hash(live.repo) == before_repo


def test_live_real_timeout_fails_safely_with_termination_timeout(live):
    from aurora.ai_gateway.contracts import GatewayDenied

    before_repo = _tree_hash(live.repo)
    jobs_before = _jobs()
    w, _ = live.worker(timeout=30)
    t0 = time.monotonic()
    with pytest.raises(GatewayDenied) as ei:
        w.generate()
    took = time.monotonic() - t0
    assert ei.value.code == "provider_error" and ei.value.reason == "timeout", (ei.value.code, ei.value.reason)
    assert w.inference["termination"] == "timeout" and w.inference["timeout_seconds"] == 30
    assert 25 <= took < 90, took                      # ~30 s, one attempt (no automatic retry for this purpose)
    assert w.last is None                             # no proposal exists
    deadline = time.monotonic() + 15
    while _infer_threads() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not _infer_threads()
    assert _jobs() <= jobs_before
    assert _tree_hash(live.repo) == before_repo
