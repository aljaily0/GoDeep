"""Durable workflow definition for one engineering execution (``aurora.workflow`` engine).

Deterministic generator: every side effect lives in the named activities (implemented by the hosting backend).
Order: exe.authorize, exe.prepare_workspace, exe.generate, exe.validate_patch, exe.build_test, exe.verify,
exe.finalize. Any failure -> exe.fail with the stage and a stable error code. Activities receive ``base`` (ids) plus the
refs returned by earlier activities; refs are opaque to the workflow."""
from __future__ import annotations

from aurora.workflow import ActivityError, RetryPolicy, WorkflowContext

EXECUTION_WORKFLOW_NAME = "engineering_execution/1"
_BASE_KEYS = ("tenant_id", "task_id", "execution_id", "trace_id", "repository_id", "plan_version", "plan_digest",
              "execution_request_id", "requested_by")
_R3 = RetryPolicy(max_attempts=3)
_R5 = RetryPolicy(max_attempts=5)
_ONCE = RetryPolicy(max_attempts=1)


def engineering_execution_workflow(ctx: WorkflowContext, inp: dict):
    base = {k: inp.get(k) for k in _BASE_KEYS}
    stage = "authorize"
    try:
        yield ctx.activity("exe.authorize", base, retry=_R3)
        stage = "prepare_workspace"
        ws = yield ctx.activity("exe.prepare_workspace", base, retry=_R3)
        refs = {"workspace_ref": ws["workspace_ref"]}
        stage = "generate"
        gen = yield ctx.activity("exe.generate", base | refs, retry=_ONCE)      # a model call: never blindly repeated
        refs["proposal_ref"] = gen["proposal_ref"]
        stage = "validate_patch"
        val = yield ctx.activity("exe.validate_patch", base | refs, retry=_R3)
        if not val["valid"]:
            raise ActivityError("exe.validate_patch", val.get("error") or "patch_invalid")
        refs["validation_ref"] = val["validation_ref"]
        stage = "build_test"
        chk = yield ctx.activity("exe.build_test", base | refs, retry=_R3)
        refs["checks_ref"] = chk["checks_ref"]
        if not chk["allowed"]:
            raise ActivityError("exe.build_test", chk.get("error") or "checks_failed")
        stage = "verify"
        ver = yield ctx.activity("exe.verify", base | refs, retry=_R3)
        refs["verification_ref"] = ver["verification_ref"]
        if ver["verdict"] != "pass":
            raise ActivityError("exe.verify", f"verdict_{ver['verdict']}")
        stage = "finalize"
        fin = yield ctx.activity("exe.finalize", base | refs, retry=_R3)
        return {"status": "succeeded", "result_tree": fin.get("result_tree"), "result_ref": fin.get("result_ref")}
    except ActivityError as exc:
        yield ctx.activity("exe.fail", base | {"stage": stage, "error": exc.error}, retry=_R5)
        return {"status": "failed", "stage": stage, "error": exc.error}
