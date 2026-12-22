"""Durable workflow definition for one engineering analysis run (``aurora.workflow`` engine).

Deterministic generator: all side effects live in the named activities (implemented by the hosting backend).
Activity inputs: every activity gets ``base`` = {tenant_id, task_id, execution_id, trace_id, repository_id,
request_hash, revision_attempt, feedback}; later ones add the refs returned by earlier ones.
"""
from __future__ import annotations

from aurora.workflow import ActivityError, RetryPolicy, WorkflowContext

WORKFLOW_NAME = "engineering_analysis/1"
_BASE_KEYS = ("tenant_id", "task_id", "execution_id", "trace_id", "repository_id", "request_hash",
              "revision_attempt", "feedback")
_R3 = RetryPolicy(max_attempts=3)
_R5 = RetryPolicy(max_attempts=5)
MAX_PLAN_ATTEMPTS = 2


def engineering_analysis_workflow(ctx: WorkflowContext, inp: dict):
    base = {k: inp.get(k) for k in _BASE_KEYS}
    stage = "mark_analyzing"
    try:
        yield ctx.activity("eng.mark_analyzing", base, retry=_R3)
        stage = "interpret"
        interp = yield ctx.activity("eng.interpret", base, retry=_R3)
        stage = "collect_context"
        refs = {"interpretation_ref": interp["interpretation_ref"]}
        context = yield ctx.activity("eng.collect_context", base | refs, retry=_R3)
        refs["context_ref"] = context["context_ref"]
        stage = "plan"
        plan = yield ctx.activity("eng.plan", base | refs | {"attempt": 1}, retry=_R3)
        if not plan["valid"] and plan["attempt"] < MAX_PLAN_ATTEMPTS:
            plan = yield ctx.activity("eng.plan", base | refs | {"attempt": plan["attempt"] + 1,
                                                                  "feedback_from": plan["plan_ref"]}, retry=_R3)
        stage = "persist_plan"
        saved = yield ctx.activity("eng.persist_plan", base | refs | {"plan_ref": plan["plan_ref"],
                                                                      "plan_digest": plan["plan_digest"]}, retry=_R3)
        if not saved["valid"]:
            stage = "validation"
            raise ActivityError("eng.persist_plan", "plan_invalid")
        stage = "verify_plan"
        ver = yield ctx.activity("eng.verify_plan", base | refs | {"plan_version": saved["plan_version"],
                                                                   "plan_digest": saved["plan_digest"]}, retry=_R3)
        if ver["verdict"] != "pass":
            stage = "verification"
            raise ActivityError("eng.verify_plan", f"verdict_{ver['verdict']}")
        stage = "await_approval"
        yield ctx.activity("eng.await_approval", base | {"plan_version": saved["plan_version"],
                                                         "plan_digest": saved["plan_digest"]}, retry=_R3)
        return {"status": "awaiting_approval", "plan_version": saved["plan_version"],
                "plan_digest": saved["plan_digest"]}
    except ActivityError as exc:
        yield ctx.activity("eng.fail", base | {"stage": stage, "error": exc.error}, retry=_R5)
        return {"status": "failed", "stage": stage, "error": exc.error}
