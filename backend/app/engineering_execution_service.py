"""Governed engineering EXECUTION (AURORA Phase 4+5; see docs/01-architecture/ai-architecture/ENGINEERING_EXECUTION.md).

One execution = one `KernelAgentExecution` (agent `engineering-executor`) driven by the durable aurora workflow
`engineering_execution/1`. The kernel (aurora/aurora/engineering/execution) supplies the isolated git workspace, the
gateway-backed code generation worker, the sandboxed checks and the independent result verifier; THIS module supplies:

  * intake (`start_execution`): every precondition is re-checked in the caller's transaction (APPROVED task, execution
    request bound to the latest approved plan version + digest, repository revision unchanged, kill switch off, executor
    enabled, repository execution profile, no other running execution);
  * the workflow ACTIVITIES (`ExecutionActivities`): each is idempotent by (execution, artifact kind) or by checking the
    task state first, so a retry or a duplicate delivery never produces a second artifact, event or model call;
  * failure / cancellation / review handling, advancement and recovery.

Security properties enforced HERE (not in the model): the source repository path comes ONLY from `provider_for`
(re-authorized at every activity) and is only ever READ (`git clone --no-local`); every model call goes through the AI Gateway
under the codegen agent principal (tenant policy deny-by-default); every write-capable activity re-checks the kill switch,
the task state and the execution status; a cancelled execution or task makes the sandbox kill its container (polled) and
`kill_execution_containers`; the producer (`agent:engineering-codegen`) never verifies - verification is the non-agent
principal `service:engineering-result-verifier` and acceptance is a human with `tasks.approve`. Nothing is committed, pushed,
merged or deployed. Event `details` carry only ids, digests, counts, statuses and codes (never code, prompts or log output).

Workspace lifecycle: the checkout (with the result git tree) is KEPT until the review decision (accept/reject) and removed
right after it; failed and cancelled runs are removed at once. The reviewed diff survives in the immutable artifacts.
"""
from __future__ import annotations

import json
import logging
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from aurora.agent_contract import (AgentCapability, AgentManifest, AutonomyLevel, ExecutionEnvironment,
                                   ModelRequirements, SecurityPolicy)
from aurora.ai_gateway.contracts import GatewayDenied
from aurora.engineering.execution import (
    CHANGESET_SCHEMA, CODEGEN_AGENT_ID, CODEGEN_AGENT_REF, CODEGEN_AGENT_VERSION, CODEGEN_PROMPT_VERSION,
    EXECUTION_WORKFLOW_NAME, PROFILES, RESULT_VERIFIER_PRINCIPAL, CodegenContext, CodegenError, ExecutionCancelled,
    GatewayCodingWorker, PlanScopeError, PreparedWorkspace, ProfileUnavailable, VerifierRefused, WorkspaceError,
    cleanup, engineering_execution_workflow, finalize_result, get_profile, kill_execution_containers, plan_coverage,
    prepare_workspace, profile_json, read_source_files, run_checks, scope_from_plan, verify_result)
from aurora.engineering.plan_validation import plan_digest
from aurora.swe_contract import PatchProposal, WorkerIdentity
from aurora.swe_patch import PatchError, diff_paths
from aurora.swe_verifiers import policy_check
from aurora.workflow import AdvanceStatus, InProcessWorkflowEngine, NonRetryableError, WorkflowError

from app import engineering_service as svc
from app import task_lifecycle as lifecycle
from app.agent_kernel import engineering_agent_enabled
from app.ai_gateway_service import _KernelKillSwitch
from app.config import settings
from app.engineering_repos import RepoAuthError, provider_for, source_dir
from app.enterprise_core import CURRENT_POLICY_VERSION, append_audit_event, enqueue_outbox_event
from app.problem import get_correlation_id, get_trace_id
from app.kernel_stores import PgWorkflowHistoryStore
from app.models import (EngineeringRepository, KernelAgentExecution, Task, TaskPlan, VerificationRecord, now_utc)

log = logging.getLogger("ai_business_os.engineering_execution")

EXECUTOR_AGENT_ID = "engineering-executor"
EXECUTOR_AGENT_VERSION = "1.0.0"
EXECUTOR_REF = f"{EXECUTOR_AGENT_ID}@{EXECUTOR_AGENT_VERSION}"
EXECUTOR_PRINCIPAL = "service:engineering-executor"       # the requester of the sandboxed center (never a verifier)
VERIFIER_KIND = "engineering_result"

WORKSPACE_KIND = "engineering.exec.workspace"
PROPOSAL_KIND = "engineering.exec.proposal"
VALIDATION_KIND = "engineering.exec.patch_validation"
CHECKS_KIND = "engineering.exec.checks"
VERIFICATION_KIND = "engineering.exec.verification"
RESULT_KIND = "engineering.exec.result"

# Test seam ONLY (never set in production): probe / command_runner replace the docker CLI, git replaces the git binary,
# static_analysis forces ruff on/off, poll_seconds speeds up the cancel polling.
SANDBOX_HOOKS: dict[str, Any] = {}

RUNNABLE_STATES = frozenset({lifecycle.APPROVED, lifecycle.EXECUTING, lifecycle.VERIFYING})
LIVE_STATES = frozenset({lifecycle.EXECUTING, lifecycle.VERIFYING})          # the sandbox may only run in these

# Codes meaning "the execution itself failed" (status failed); any other code is a refusal by policy (status blocked).
EXEC_FAILED_CODES = svc.FAILED_CODES | frozenset({
    "tests_failed", "build_failed", "secret_detected", "scope_violation", "patch_invalid", "change_invalid", "path_unsafe",
    "content_invalid", "content_too_large", "too_many_changes", "source_withheld", "source_unavailable",
    "empty_change_set", "no_op_change", "checks_failed", "verification_failed", "verification_inconclusive",
    "sandbox_unavailable", "workspace_failed", "result_conflict", "result_mismatch", "scope_invalid", "scope_empty",
    "scope_too_large", "git_unavailable", "dependency_violation", "execution_failed", "workspace_dirty"})

_REPO_STATUS = {"repository_not_found": 404, "repository_disabled": 409, "repository_root_not_configured": 403,
                "repository_not_allowlisted": 403, "repository_provider_unsupported": 422, "repository_unavailable": 422}
_STABLE_CODE = re.compile(r"^[a-z][a-z0-9_]{2,80}$")
_ENGINE_CODES = {"verdict_fail": "verification_failed", "verdict_inconclusive": "verification_inconclusive"}


class ExecutionRefused(Exception):
    """A precondition failed. `code` is stable; `status` is the HTTP status the API maps it to (activities ignore it)."""

    def __init__(self, code: str, message: str = "", status: int = 409) -> None:
        super().__init__(code)
        self.code, self.message, self.status = code, message or code, status


class StopRun(Exception):
    """The run must stop: `reason` is `cancelled`, `kill_switch_active` or `task_not_executable`/`execution_not_running`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# --------------------------------------------------------------------------------------------------------- manifest
def build_codegen_manifest() -> AgentManifest:
    """The gateway principal of code generation. Registered/activated only when AURORA_ENGINEERING_EXECUTOR=1
    (`app.agent_kernel.build_default_kernel`). It has no tools, no network and no secrets: it only returns a change set."""
    return AgentManifest(
        id=CODEGEN_AGENT_ID, name="AURORA Engineering Code Generation Agent", version=CODEGEN_AGENT_VERSION,
        domain="engineering",
        description="Turns an approved engineering plan into a structured change set; it cannot execute anything.",
        capabilities=[AgentCapability(name="generate_change_set", description="Structured change set for approved paths",
                                      input_schema={"type": "object"}, output_schema=CHANGESET_SCHEMA)],
        tool_permissions=[], execution_environment=ExecutionEnvironment(runtime="python", isolation="process"),
        autonomy_level=AutonomyLevel.L0, max_autonomy_level=AutonomyLevel.L0,
        security_policy=SecurityPolicy(network_access=False, secret_access=False, data_classification="internal"),
        model_requirements=ModelRequirements(required_features=["structured_output"]))


# -------------------------------------------------------------------------------------------------------- small helpers
def executor_enabled(config: Any = settings) -> bool:
    return str(config.aurora_engineering_executor).strip() == "1"


def instance_id(task_id: int, execution_id: int) -> str:
    return f"exe:{task_id}:{execution_id}"


def _hex(digest: str | None) -> str:
    """Bare 64-hex form of a `sha256:<hex>` digest (verification_records.subject_digest is String(64))."""
    d = str(digest or "")
    return d.split(":", 1)[1] if d.startswith("sha256:") else d


def _workspace_root(config: Any) -> str:
    root = str(config.aurora_engineering_workspace_root or "").strip()
    if not root:
        raise ExecutionRefused("workspace_not_configured", "The workspace root is not configured")
    return root


def _git() -> str:
    return str(SANDBOX_HOOKS.get("git") or "git")


def _docker(config: Any) -> str:
    return str(config.aurora_engineering_docker or "docker")


def running_execution(db: Session, org: int, task_id: int) -> KernelAgentExecution | None:
    return db.execute(select(KernelAgentExecution).where(
        KernelAgentExecution.organization_id == org, KernelAgentExecution.task_id == task_id,
        KernelAgentExecution.agent_id == EXECUTOR_AGENT_ID, KernelAgentExecution.status == "running"
    ).order_by(KernelAgentExecution.id.desc()).limit(1)).scalar_one_or_none()


def executor_executions(db: Session, org: int, task_id: int) -> list[KernelAgentExecution]:
    return list(db.execute(select(KernelAgentExecution).where(
        KernelAgentExecution.organization_id == org, KernelAgentExecution.task_id == task_id,
        KernelAgentExecution.agent_id == EXECUTOR_AGENT_ID).order_by(KernelAgentExecution.id)).scalars())


def load_executor_execution(db: Session, org: int, execution_id: int) -> KernelAgentExecution | None:
    ex = db.get(KernelAgentExecution, execution_id)
    if ex is None or ex.organization_id != org or ex.agent_id != EXECUTOR_AGENT_ID:
        return None
    return ex


def result_verification(db: Session, org: int, execution_id: int) -> VerificationRecord | None:
    return db.execute(select(VerificationRecord).where(
        VerificationRecord.organization_id == org, VerificationRecord.execution_id == execution_id,
        VerificationRecord.verifier_kind == VERIFIER_KIND).order_by(
        VerificationRecord.created_at.desc(), VerificationRecord.id.desc())).scalars().first()


def _status_for(code: str) -> str:
    return "failed" if code in EXEC_FAILED_CODES else "blocked"


def pick_code(engine_error: Any, remembered: str | None) -> str:
    """The stable failure code: the activity's own return value when it is one, else the code remembered on the run row
    (the engine records only the exception TYPE of a raised activity)."""
    e = _ENGINE_CODES.get(str(engine_error or ""), str(engine_error or ""))
    if _STABLE_CODE.match(e) and e != "attempts_exhausted":
        return e
    return (remembered or e or "execution_failed")[:100]


def stop_reason(rt: svc.EngineeringRuntime, db: Session, org: int, ex: KernelAgentExecution | None,
                task: Task | None, states: frozenset[str]) -> str | None:
    """Why this run must not continue (None = it may). Fail closed: an unreadable kill switch counts as active."""
    if ex is None or ex.organization_id != org:
        return "execution_not_running"
    if ex.status == "cancelled":
        return "cancelled"
    if ex.status != "running":
        return "execution_not_running"
    if task is None or task.journey_state == lifecycle.CANCELLED:
        return "cancelled"
    if task.journey_state not in states:
        return "task_not_executable"
    try:
        if rt.kernel_provider().kill_switch_scope(db, org) is not None:
            return "kill_switch_active"
    except Exception:                                                          # noqa: BLE001 - fail closed
        return "kill_switch_active"
    return None


# ------------------------------------------------------------------------------------------------- workspace plumbing
def restore_workspace(config: Any, org: int, task_id: int, execution_id: int) -> PreparedWorkspace | None:
    """The run directory of an execution WITHOUT touching git or the source (used for cleanup only)."""
    root_raw = str(config.aurora_engineering_workspace_root or "").strip()
    if not root_raw:
        return None
    root = Path(os.path.realpath(root_raw))
    run_dir = root / str(org) / f"task-{task_id}" / f"exec-{execution_id}"
    if not os.path.lexists(run_dir):
        return None
    return PreparedWorkspace(root, run_dir, run_dir / "checkout", Path("."), "", "", "", str(task_id), str(execution_id),
                             str(org), _git())


def kill_containers(config: Any, execution_id: int) -> list[str]:
    return kill_execution_containers(execution_id, docker=_docker(config),
                                     command_runner=SANDBOX_HOOKS.get("command_runner"))


def after_stop(config: Any, org: int, task_id: int, execution_id: int, *, workspace: bool = True) -> None:
    """Best-effort host cleanup AFTER the database commit of a stop/failure/review: kill containers, remove the checkout."""
    try:
        kill_containers(config, execution_id)
    except Exception:                                                          # noqa: BLE001
        log.warning("could not kill execution containers", exc_info=True)
    if workspace:
        try:
            ws = restore_workspace(config, org, task_id, execution_id)
            if ws is not None:
                cleanup(ws)
        except Exception:                                                      # noqa: BLE001
            log.warning("could not remove the execution workspace", exc_info=True)


# ------------------------------------------------------------------------------------------------------------ intake
def _plan_bound(db: Session, org: int, task: Task, version: int, digest: str) -> tuple[TaskPlan, dict]:
    """The latest APPROVED plan whose version and digest equal the request's, from its immutable artifact (tamper check)."""
    latest = db.execute(select(TaskPlan).where(TaskPlan.organization_id == org, TaskPlan.task_id == task.id)
                        .order_by(TaskPlan.version.desc()).limit(1)).scalar_one_or_none()
    if latest is None or latest.version != version or latest.content_digest != digest or latest.status != "approved":
        raise ExecutionRefused("plan_version_stale", "The plan changed since the execution request was made")
    art = svc.find_plan_artifact(db, org, task.id, latest.version)
    if art is None:
        raise ExecutionRefused("plan_integrity_error", "The plan artifact is missing")
    doc = svc.loads(art.content, {})
    if plan_digest(doc) != latest.content_digest:
        raise ExecutionRefused("plan_integrity_error", "The stored plan does not match its digest")
    return latest, doc


def _authorized_source(db: Session, org: int, repository_id: int, config: Any) -> tuple[EngineeringRepository, Any, dict]:
    repo = db.get(EngineeringRepository, repository_id)
    try:
        provider = provider_for(repo, config, organization_id=org)           # the ONLY route to the source path
        current = provider.revision().to_dict()
    except RepoAuthError as exc:
        raise ExecutionRefused(exc.code, exc.message, _REPO_STATUS.get(exc.code, 409)) from None
    return repo, provider, current


def start_execution(db: Session, *, org: int, task: Task, user_id: int, kernel: Any, config: Any = settings
                    ) -> KernelAgentExecution:
    """Stage one execution in the CALLER's transaction (task row locked by the caller). Raises ExecutionRefused; the caller
    commits, then schedules `advance_execution` (the worker recovers it if that never happens)."""
    if not executor_enabled(config):
        raise ExecutionRefused("engineering_executor_disabled", "Engineering execution is not enabled", 503)
    if not engineering_agent_enabled():
        raise ExecutionRefused("engineering_agent_disabled", "The engineering agent is not enabled", 503)
    if task.journey_state != lifecycle.APPROVED:
        if running_execution(db, org, task.id) is not None:
            raise ExecutionRefused("execution_already_started", "An execution is already running for this task")
        raise ExecutionRefused("task_not_approved", f"Task is {task.journey_state}; expected APPROVED")
    req_art = svc.find_artifact_by_task(db, org, task.id, svc.EXECUTION_REQUEST_KIND)
    if req_art is None:
        raise ExecutionRefused("execution_request_missing", "No execution request exists for this task")
    if running_execution(db, org, task.id) is not None:
        raise ExecutionRefused("execution_already_started", "An execution is already running for this task")
    req = svc.loads(req_art.content, {})
    plan, _doc = _plan_bound(db, org, task, int(req.get("plan_version", 0)), str(req.get("plan_digest", "")))
    scope = kernel.kill_switch_scope(db, org)                          # emergency stop: refuse (fail closed on error)
    if scope is not None:
        raise ExecutionRefused("kill_switch_active", f"A {scope} kill switch is active; execution is refused", 503)
    repo, _provider, current = _authorized_source(db, org, int((req.get("repository") or {}).get("id", -1)), config)
    if not current.get("commit"):
        raise ExecutionRefused("repository_not_versioned", "The repository has no git revision")
    if not svc.revision_matches((req.get("repository") or {}).get("revision", {}), current):
        raise ExecutionRefused("repository_revision_changed", "The repository changed since the plan was made")
    try:
        get_profile(repo.execution_profile)
    except ProfileUnavailable as exc:
        raise ExecutionRefused(exc.code, "The repository has no available execution profile") from None
    ex = KernelAgentExecution(
        organization_id=org, task_id=task.id, agent_id=EXECUTOR_AGENT_ID, agent_version=EXECUTOR_AGENT_VERSION,
        status="running", trace_id=get_trace_id() or uuid.uuid4().hex, requested_by_kind="user", requested_by_id=str(user_id),
        policy_version=CURRENT_POLICY_VERSION, correlation_id=(get_correlation_id() or "")[:64] or None)
    db.add(ex)
    db.flush()
    ex.workflow_instance_id = instance_id(task.id, ex.id)
    append_audit_event(db, org, user_id, "engineering.execution.started", "agent_execution", ex.id,
                       {"task_id": task.id, "execution_id": ex.id, "agent": EXECUTOR_REF, "trace_id": ex.trace_id,
                        "plan_version": plan.version, "plan_digest": plan.content_digest, "repository_id": repo.id,
                        "execution_request_artifact": req_art.id, "profile": repo.execution_profile})
    enqueue_outbox_event(db, org, "aurora.engineering.execution.started.v1", "agent_execution", ex.id,
                         {"execution_id": ex.id, "organization_id": org, "task_id": task.id, "agent_id": EXECUTOR_AGENT_ID,
                          "agent_version": EXECUTOR_AGENT_VERSION, "plan_version": plan.version,
                          "plan_digest": plan.content_digest, "trace_id": ex.trace_id,
                          "requested_by": f"user:{user_id}"})
    return ex


def workflow_input(db: Session, org: int, ex: KernelAgentExecution) -> dict:
    """Derived from the persisted execution request (nothing else needs storing): the activities re-verify it."""
    req_art = svc.find_artifact_by_task(db, org, ex.task_id, svc.EXECUTION_REQUEST_KIND)
    if req_art is None:
        raise ExecutionRefused("execution_request_missing")
    req = svc.loads(req_art.content, {})
    return {"tenant_id": str(org), "task_id": ex.task_id, "execution_id": ex.id, "trace_id": ex.trace_id,
            "repository_id": (req.get("repository") or {}).get("id"), "plan_version": req.get("plan_version"),
            "plan_digest": req.get("plan_digest"), "execution_request_id": req_art.id,
            "requested_by": f"user:{ex.requested_by_id}"}


# --------------------------------------------------------------------------------------------- terminal transitions
def _complete_events(db: Session, org: int, ex: KernelAgentExecution, *, status: str, code: str | None, stage: str,
                     actor: int | None = None) -> None:
    append_audit_event(db, org, actor, f"engineering.execution.{status}", "agent_execution", ex.id,
                       {"task_id": ex.task_id, "execution_id": ex.id, "status": status, "code": code, "stage": stage})
    enqueue_outbox_event(db, org, "aurora.engineering.execution.completed.v1", "agent_execution", ex.id, {
        "execution_id": ex.id, "organization_id": org, "task_id": ex.task_id, "agent_id": EXECUTOR_AGENT_ID,
        "status": status, "code": code, "result_digest": ex.result_digest, "trace_id": ex.trace_id})


def settle_cancelled(db: Session, org: int, execution_id: int, *, stage: str = "stopped") -> bool:
    """The task was cancelled (generic route) or the run noticed it: mark the execution cancelled. Caller commits."""
    ex = load_executor_execution(db, org, execution_id)
    if ex is None or ex.status != "running":
        return False
    ex.status, ex.error, ex.completed_at = "cancelled", "execution_cancelled", now_utc()
    _complete_events(db, org, ex, status="cancelled", code="execution_cancelled", stage=stage)
    db.flush()
    return True


def fail_execution(db: Session, org: int, execution_id: int, code: str, stage: str) -> bool:
    """Terminal failure of one execution (idempotent): execution failed|blocked with the stable code, task -> FAILED
    (op execution_failed, via EXECUTING when it never started). A cancelled task settles as cancelled. Caller commits."""
    ex = load_executor_execution(db, org, execution_id)
    if ex is None or ex.status != "running":
        return False
    task = lifecycle.load_task_for_update(db, org, ex.task_id)
    if task is None or task.journey_state == lifecycle.CANCELLED:
        return settle_cancelled(db, org, execution_id, stage=stage)
    code = (code or ex.error or "execution_failed")[:100]
    ex.status, ex.error, ex.completed_at = _status_for(code), code, now_utc()
    if task.journey_state in RUNNABLE_STATES:
        details = {"execution_id": ex.id, "stage": stage, "code": code, "agent": EXECUTOR_REF}
        if task.journey_state == lifecycle.APPROVED:
            lifecycle.transition(db, task, lifecycle.EXECUTING, actor_user_id=None, actor_kind="agent",
                                 operation="execution_started", details={**details, "failed_before_start": True})
        lifecycle.transition(db, task, lifecycle.FAILED, actor_user_id=None, actor_kind="agent",
                             operation="execution_failed", reason=code, details=details)
    _complete_events(db, org, ex, status=ex.status, code=code, stage=stage)
    db.flush()
    return True


def finalize_failure(rt: svc.EngineeringRuntime, org: int, execution_id: int, code: str, stage: str) -> None:
    task_id: int | None = None
    with rt.tenant_session(org) as db:
        ex = load_executor_execution(db, org, execution_id)
        task_id = ex.task_id if ex is not None else None
        if fail_execution(db, org, execution_id, code, stage):
            db.commit()
        else:
            db.rollback()
            task_id = None
    if task_id is not None:
        after_stop(rt.config, org, task_id, execution_id)


def cancel_execution(db: Session, *, org: int, ex: KernelAgentExecution, task: Task, user_id: int, reason: str) -> bool:
    """User cancellation (API). Idempotent: an already cancelled execution returns False. Task row locked by the caller.
    Raises ExecutionRefused when the execution already finished another way."""
    if ex.status == "cancelled":
        return False
    if ex.status != "running":
        raise ExecutionRefused("execution_not_cancellable", f"The execution is {ex.status}")
    if task.journey_state in RUNNABLE_STATES:
        lifecycle.transition(db, task, lifecycle.CANCELLED, actor_user_id=user_id, operation="execution_cancelled",
                             reason=reason, details={"execution_id": ex.id, "agent": EXECUTOR_REF})
    ex.status, ex.error, ex.completed_at = "cancelled", "execution_cancelled", now_utc()
    _complete_events(db, org, ex, status="cancelled", code="execution_cancelled", stage="cancelled", actor=user_id)
    db.flush()
    return True


def review_result(db: Session, *, org: int, task: Task, user_id: int, execution_id: int, decision: str,
                  diff_sha256: str | None = None, comment: str = "") -> dict:
    """Human accept / reject of a verified result (task row locked by the caller; the caller already checked
    tasks.approve and the self-review rule). Accept needs a PASS verdict of the independent verifier and the exact
    diff digest. VERIFYING -> COMPLETED (result_accepted) | REJECTED (result_rejected). No git operation of any kind."""
    ex = load_executor_execution(db, org, execution_id)
    if ex is None or ex.task_id != task.id:
        raise ExecutionRefused("execution_not_found", "Execution not found", 404)
    ver = result_verification(db, org, ex.id)
    if decision == "accepted" and (ver is None or ver.verdict != "pass"):
        raise ExecutionRefused("verification_not_passed", "The independent verification did not pass")
    if task.journey_state != lifecycle.VERIFYING:
        raise ExecutionRefused("task_not_awaiting_review", f"Task is {task.journey_state}; expected VERIFYING")
    if ex.status != "succeeded":
        raise ExecutionRefused("execution_not_succeeded", f"The execution is {ex.status}")
    result = svc.get_artifact(db, org, ex.id, RESULT_KIND)
    if result is None:
        raise ExecutionRefused("result_not_found", "The execution has no result", 404)
    result_doc = svc.loads(result.content, {})
    digest = result_doc.get("diff_sha256", "")
    if decision == "accepted" and _hex(diff_sha256) != _hex(digest):
        raise ExecutionRefused("result_digest_mismatch", "The digest does not match the reviewed result")
    details = {"execution_id": ex.id, "decision": decision, "diff_sha256": digest,
               "result_tree": result_doc.get("result_tree"), "base_commit": result_doc.get("base_commit"),
               "files": len(result_doc.get("files", []))}
    lifecycle.transition(
        db, task, lifecycle.COMPLETED if decision == "accepted" else lifecycle.REJECTED, actor_user_id=user_id,
        operation="result_accepted" if decision == "accepted" else "result_rejected", reason=comment, details=details)
    append_audit_event(db, org, user_id, f"engineering.result.{decision}", "agent_execution", ex.id,
                       {**details, "task_id": task.id})
    enqueue_outbox_event(db, org, "aurora.engineering.result.reviewed.v1", "agent_execution", ex.id, {
        "task_id": task.id, "execution_id": ex.id, "organization_id": org, "decision": decision,
        "diff_sha256": digest, "result_tree": result_doc.get("result_tree"), "reviewed_by": user_id})
    return details


# ------------------------------------------------------------------------------------------------------------ context
@dataclass
class RunContext:
    org: int
    task: Task
    ex: KernelAgentExecution
    repo: EngineeringRepository
    provider: Any
    current: dict
    req: dict
    plan: TaskPlan
    plan_doc: dict
    classification: str
    profile_id: str | None
    source: str = ""


class ExecutionActivities:
    """The activities of `engineering_execution/1`. Each takes (input, idempotency_key) and returns a JSON dict."""

    def __init__(self, rt: svc.EngineeringRuntime) -> None:
        self.rt = rt

    def registry(self) -> dict[str, Callable[[dict, str], dict]]:
        return {"exe.authorize": self.authorize, "exe.prepare_workspace": self.prepare, "exe.generate": self.generate,
                "exe.validate_patch": self.validate_patch, "exe.build_test": self.build_test, "exe.verify": self.verify,
                "exe.finalize": self.finalize, "exe.fail": self.fail}

    # -- shared -------------------------------------------------------------------------------------------------
    def _guard(self, inp: dict, fn: Callable[[], dict]) -> dict:
        org, execution_id = int(inp["tenant_id"]), int(inp["execution_id"])

        def remember(code: str) -> None:
            svc._remember_error(self.rt, org, execution_id, code)

        try:
            return fn()
        except NonRetryableError:
            raise
        except ExecutionCancelled:
            self._stopped(org, execution_id, self._why_stopped(org, execution_id))
        except StopRun as stop:
            self._stopped(org, execution_id, stop.reason)
        except GatewayDenied as exc:
            # engineering_codegen is LOCAL-ONLY: with no local model the gateway finds no authorised provider (external ones
            # are denied for this purpose); reported as one stable code, never an external fallback
            code = "local_inference_unavailable" if exc.code == "no_authorized_provider" else exc.code
            remember(code)
            raise NonRetryableError(code) from None
        except (CodegenError, WorkspaceError, PlanScopeError, VerifierRefused, ProfileUnavailable, ExecutionRefused) as exc:
            code = "execution_profile_unavailable" if isinstance(exc, ProfileUnavailable) else exc.code
            remember(code)
            if isinstance(exc, WorkspaceError) and code in ("workspace_failed", "git_unavailable"):
                raise RuntimeError(code) from None                                         # transient: retried
            raise NonRetryableError(code) from None
        except RepoAuthError as exc:
            remember(exc.code)
            raise NonRetryableError(exc.code) from None
        raise AssertionError("unreachable")                                                # pragma: no cover

    def _why_stopped(self, org: int, execution_id: int) -> str:
        with self.rt.tenant_session(org) as db:
            ex = load_executor_execution(db, org, execution_id)
            task = db.get(Task, ex.task_id) if ex is not None else None
            return stop_reason(self.rt, db, org, ex, task, LIVE_STATES | {lifecycle.APPROVED}) or "cancelled"

    def _stopped(self, org: int, execution_id: int, reason: str) -> None:
        if reason in ("cancelled", "execution_not_running"):
            with self.rt.tenant_session(org) as db:
                ex = load_executor_execution(db, org, execution_id)
                task_id = ex.task_id if ex is not None else None
                if settle_cancelled(db, org, execution_id, stage="activity"):
                    db.commit()
            if task_id is not None:
                after_stop(self.rt.config, org, task_id, execution_id)
            raise NonRetryableError("execution_cancelled")
        svc._remember_error(self.rt, org, execution_id, reason)
        raise NonRetryableError(reason)

    def _cancel_check(self, org: int, execution_id: int) -> Callable[[], bool]:
        def check() -> bool:
            try:
                with self.rt.tenant_session(org) as db:
                    ex = load_executor_execution(db, org, execution_id)
                    task = db.get(Task, ex.task_id) if ex is not None else None
                    return stop_reason(self.rt, db, org, ex, task, LIVE_STATES) is not None
            except Exception:                                                              # noqa: BLE001 - fail closed
                return True
        return check

    def _run(self, db: Session, inp: dict, *, states: frozenset[str] = LIVE_STATES, lock: bool = False) -> RunContext:
        """Load + AUTHORIZE one activity: execution/task bound to the input, run still allowed (status, task state, kill
        switch), the plan still the approved one, the repository re-authorized through `provider_for`."""
        org, task_id, execution_id = int(inp["tenant_id"]), int(inp["task_id"]), int(inp["execution_id"])
        ex = load_executor_execution(db, org, execution_id)
        if ex is None or ex.task_id != task_id:
            raise NonRetryableError("execution_not_found")
        task = (lifecycle.load_task_for_update(db, org, task_id) if lock else
                db.execute(select(Task).where(Task.id == task_id, Task.company_id == org)).scalar_one_or_none())
        reason = stop_reason(self.rt, db, org, ex, task, states)
        if reason is not None:
            raise StopRun(reason)
        if not executor_enabled(self.rt.config):
            raise ExecutionRefused("engineering_executor_disabled", status=503)
        req_art = svc.find_artifact_by_task(db, org, task_id, svc.EXECUTION_REQUEST_KIND)
        if req_art is None or req_art.id != inp.get("execution_request_id"):
            raise ExecutionRefused("execution_request_missing")
        req = svc.loads(req_art.content, {})
        if req.get("plan_version") != inp.get("plan_version") or req.get("plan_digest") != inp.get("plan_digest"):
            raise ExecutionRefused("plan_version_stale")
        plan, doc = _plan_bound(db, org, task, int(req["plan_version"]), str(req["plan_digest"]))
        repo, provider, current = _authorized_source(db, org, int(inp["repository_id"]), self.rt.config)
        ws_art = svc.get_artifact(db, org, ex.id, WORKSPACE_KIND)
        profile_id = svc.loads(ws_art.content, {}).get("profile") if ws_art is not None else repo.execution_profile
        return RunContext(org, task, ex, repo, provider, current, req, plan, doc, repo.classification, profile_id,
                          source_dir(provider))

    def _profile(self, r: RunContext):
        return get_profile(r.profile_id)

    def _workspace(self, r: RunContext) -> PreparedWorkspace:
        """Idempotent per execution (kernel): the same checkout is reused; a moved source revision is refused."""
        commit = r.current.get("commit")
        if not commit or not svc.revision_matches((r.req.get("repository") or {}).get("revision", {}), r.current):
            raise ExecutionRefused("repository_revision_changed")
        return prepare_workspace(r.source, commit, _workspace_root(self.rt.config), task_id=r.task.id,
                                 execution_id=r.ex.id, tenant_id=r.org, git=_git())

    def _proposal(self, db: Session, r: RunContext) -> tuple[PatchProposal, dict]:
        art = svc.get_artifact(db, r.org, r.ex.id, PROPOSAL_KIND)
        if art is None:
            raise NonRetryableError("proposal_missing")
        doc = svc.loads(art.content, {})
        try:
            proposal = PatchProposal.build(
                order_id=doc["order_id"], worker=WorkerIdentity(**doc["worker"]), base_tree_digest=doc["base_tree_digest"],
                diff=doc["diff"], touched_paths=tuple(doc.get("touched_paths", ())), summary=doc.get("summary", ""))
        except (KeyError, TypeError, ValueError):
            raise NonRetryableError("proposal_integrity_error") from None
        if proposal.diff_sha256 != doc.get("diff_sha256"):
            raise NonRetryableError("proposal_integrity_error")
        return proposal, doc

    # -- 1. authorize ---------------------------------------------------------------------------------------------
    def authorize(self, inp: dict, key: str) -> dict:
        def run() -> dict:
            with self.rt.tenant_session(int(inp["tenant_id"])) as db:
                r = self._run(db, inp, states=RUNNABLE_STATES, lock=True)
                if not r.current.get("commit") or not svc.revision_matches(
                        (r.req.get("repository") or {}).get("revision", {}), r.current):
                    raise ExecutionRefused("repository_revision_changed")
                self._profile(r)
                details = {"execution_id": r.ex.id, "agent": EXECUTOR_REF, "plan_version": r.plan.version,
                           "plan_digest": r.plan.content_digest, "trace_id": r.ex.trace_id}
                if r.task.journey_state == lifecycle.APPROVED:
                    lifecycle.transition(db, r.task, lifecycle.EXECUTING, actor_user_id=None, actor_kind="agent",
                                         operation="execution_started", details=details)
                else:
                    svc.record_once(db, r.task, "execution_started", details=details)
                db.commit()
            return {}
        return self._guard(inp, run)

    # -- 2. prepare_workspace -------------------------------------------------------------------------------------
    def prepare(self, inp: dict, key: str) -> dict:
        def run() -> dict:
            org = int(inp["tenant_id"])
            with self.rt.tenant_session(org) as db:
                r = self._run(db, inp, lock=True)
                existing = svc.get_artifact(db, org, r.ex.id, WORKSPACE_KIND)
                profile = self._profile(r)
                ws = self._workspace(r)
                art = existing or svc.put_artifact(
                    db, org=org, task_id=r.task.id, execution_id=r.ex.id, kind=WORKSPACE_KIND,
                    doc={"doc_version": "engineering-workspace/1", "profile": profile.id, "base_commit": ws.base_commit,
                         "branch": ws.branch, "base_tree_digest": ws.base_tree_digest, "repository_id": r.repo.id,
                         "tenant_id": str(org), "task_id": r.task.id, "execution_id": r.ex.id},
                    producer="service:engineering-executor", classification=r.classification,
                    provenance={"plan_digest": r.plan.content_digest})
                svc.record_once(db, r.task, "workspace_prepared", details={
                    "execution_id": r.ex.id, "base_commit": ws.base_commit, "branch": ws.branch,
                    "base_tree_digest": ws.base_tree_digest, "profile": profile.id})
                db.commit()
                return {"workspace_ref": svc.artifact_ref(art)}
        return self._guard(inp, run)

    def _record_inference(self, org: int, task_id: int, ex_id: int, rec: dict | None) -> None:
        """Evidence of the one inference (no prompt/response content): purpose, provider, model, model version, timeout
        used, duration, termination reason, token usage. Best effort: it never masks the real outcome."""
        if not rec:
            return
        try:
            with self.rt.tenant_session(org) as db:
                task = lifecycle.load_task_for_update(db, org, task_id)
                if task is not None:
                    usage = rec.get("usage") or {}
                    svc.record_once(db, task, "inference_recorded", details={
                        "execution_id": ex_id, "purpose": rec.get("purpose"), "provider": rec.get("provider"),
                        "model": rec.get("model"), "model_version": rec.get("model_version"),
                        "timeout_seconds": rec.get("timeout_seconds"), "duration_ms": rec.get("duration_ms"),
                        "termination": rec.get("termination"),
                        "tokens": {k: usage.get(k) for k in ("input_tokens", "output_tokens", "total_tokens")}})
                    db.commit()
        except Exception:                                                          # noqa: BLE001
            log.warning("could not record inference evidence", exc_info=True)

    # -- 3. generate (the ONLY model call; never repeated) ----------------------------------------------------------
    def generate(self, inp: dict, key: str) -> dict:
        def run() -> dict:
            org = int(inp["tenant_id"])
            with self.rt.tenant_session(org) as db:
                r = self._run(db, inp)
                existing = svc.get_artifact(db, org, r.ex.id, PROPOSAL_KIND)
                if existing is not None:                                 # no second model call after a crash
                    return {"proposal_ref": svc.artifact_ref(existing)}
                ws = self._workspace(r)
                scope = scope_from_plan(r.plan_doc)
                ctx = CodegenContext(
                    tenant_id=str(org), task_id=r.task.id, execution_id=str(r.ex.id), trace_id=r.ex.trace_id,
                    declared_classification=svc._classification(r.classification), plan_doc=r.plan_doc, scope=scope,
                    base_tree_digest=ws.base_tree_digest, source=read_source_files(ws.checkout, scope),
                    order_id=f"exec-{r.ex.id}", requested_by=f"user:{r.ex.requested_by_id}")
                task_id, ex_id, classification, plan_digest_ = r.task.id, r.ex.id, r.classification, r.plan.content_digest
            # Per-purpose timeout: codegen has its own (bounded 30..600 s) setting; interpret/plan keep the local one.
            worker = GatewayCodingWorker(
                self.rt.gateway_for_org(org), ctx,
                timeout_seconds=float(self.rt.config.aurora_ai_codegen_timeout_seconds),
                cancel_check=self._cancel_check(org, ex_id),
                poll_seconds=float(SANDBOX_HOOKS.get("poll_seconds", 1.0)))
            try:
                gen = worker.generate()
            finally:                                  # evidence for ok | timeout | cancelled | provider_error | denied
                self._record_inference(org, task_id, ex_id, worker.inference)
            p = gen.proposal
            doc = {"doc_version": "engineering-proposal/1", "order_id": p.order_id,
                   "worker": {"worker_id": p.worker.worker_id, "version": p.worker.version},
                   "base_tree_digest": p.base_tree_digest, "diff": p.diff, "diff_sha256": p.diff_sha256,
                   "touched_paths": list(p.touched_paths), "summary": gen.summary, "changes": list(gen.changes),
                   "provenance": gen.provenance, "prompt_version": CODEGEN_PROMPT_VERSION, "agent": CODEGEN_AGENT_REF,
                   "warnings": list(gen.warnings)}
            with self.rt.tenant_session(org) as db:
                task = lifecycle.load_task_for_update(db, org, task_id)
                art = svc.put_artifact(db, org=org, task_id=task_id, execution_id=ex_id, kind=PROPOSAL_KIND, doc=doc,
                                       producer=f"agent:{CODEGEN_AGENT_REF}", classification=classification,
                                       provenance=gen.provenance)
                svc.record_once(db, task, "code_generated", details={
                    "execution_id": ex_id, "diff_sha256": p.diff_sha256, "files": len(gen.changes),
                    "additions": sum(c["additions"] for c in gen.changes),
                    "deletions": sum(c["deletions"] for c in gen.changes), "plan_digest": plan_digest_,
                    "agent": CODEGEN_AGENT_REF})
                db.commit()
                return {"proposal_ref": svc.artifact_ref(art)}
        return self._guard(inp, run)

    # -- 4. validate_patch ------------------------------------------------------------------------------------------
    def validate_patch(self, inp: dict, key: str) -> dict:
        def run() -> dict:
            org = int(inp["tenant_id"])
            with self.rt.tenant_session(org) as db:
                r = self._run(db, inp, lock=True)
                existing = svc.get_artifact(db, org, r.ex.id, VALIDATION_KIND)
                if existing is not None:
                    d = svc.loads(existing.content, {})
                    return {"validation_ref": svc.artifact_ref(existing), "valid": bool(d.get("valid")),
                            "error": d.get("error")}
                proposal, _doc = self._proposal(db, r)
                ws_art = svc.get_artifact(db, org, r.ex.id, WORKSPACE_KIND)
                base_digest = svc.loads(ws_art.content, {}).get("base_tree_digest") if ws_art else None
                issues: list[dict] = []
                paths: tuple[str, ...] = ()
                try:
                    paths = diff_paths(proposal.diff)
                except PatchError as exc:
                    issues.append({"code": "diff_invalid", "severity": "error", "message": str(exc)[:200]})
                if base_digest is None or proposal.base_tree_digest != base_digest:
                    issues.append({"code": "base_changed", "severity": "error",
                                   "message": "the proposal was not made against the prepared base"})
                if paths:
                    try:
                        scope = scope_from_plan(r.plan_doc)
                        for check in ("scope", "budget", "dependency"):
                            ok, why, _ = policy_check(check, proposal.diff, scope, paths)
                            if not ok:
                                issues.append({"code": f"{check}_violation", "severity": "error",
                                               "message": "; ".join(why)[:300]})
                        issues.extend(plan_coverage(r.plan_doc, paths))
                    except PlanScopeError as exc:
                        issues.append({"code": exc.code, "severity": "error", "message": str(exc)[:200]})
                errors = [i for i in issues if i["severity"] == "error"]
                valid = not errors
                error = None if valid else (
                    "scope_violation" if any("scope" in i["code"] for i in errors) else "patch_invalid")
                art = svc.put_artifact(
                    db, org=org, task_id=r.task.id, execution_id=r.ex.id, kind=VALIDATION_KIND,
                    doc={"valid": valid, "error": error, "issues": issues, "files": len(paths), "paths": list(paths),
                         "diff_sha256": proposal.diff_sha256}, producer="service:engineering-executor",
                    classification=r.classification)
                svc.record_once(db, r.task, "patch_validated", details={
                    "execution_id": r.ex.id, "valid": valid, "files": len(paths), "errors": len(errors),
                    "diff_sha256": proposal.diff_sha256})
                db.commit()
                return {"validation_ref": svc.artifact_ref(art), "valid": valid, "error": error}
        return self._guard(inp, run)

    # -- 5. build_test (sandbox) ------------------------------------------------------------------------------------
    @staticmethod
    def _checks_error(doc: dict) -> str:
        def st(name: str) -> str:
            return str((doc.get(name) or {}).get("status", ""))
        if doc.get("status") == "unavailable":
            return "sandbox_unavailable"
        if st("build") != "passed":
            return "build_failed"
        if st("tests") != "passed":
            return "tests_failed"
        if st("secret_scan") == "failed":
            return "secret_detected"
        if st("plan_coverage") == "failed":
            return "scope_violation"
        if st("dependency_scan") == "failed":
            return "dependency_violation"
        return "checks_failed"

    def _checks_events(self, db: Session, task: Task, ex_id: int, doc: dict) -> None:
        tests, build = doc.get("tests") or {}, doc.get("build") or {}
        counts = (tests.get("details") or {}).get("counts") or {}
        svc.record_once(db, task, "build_completed", details={
            "execution_id": ex_id, "status": build.get("status"),
            "returncode": (build.get("details") or {}).get("returncode")})
        svc.record_once(db, task, "tests_completed", details={
            "execution_id": ex_id, "status": tests.get("status"), "ran": counts.get("ran"),
            "failures": counts.get("failures", 0), "errors": counts.get("errors", 0),
            "returncode": (tests.get("details") or {}).get("returncode")})
        svc.record_once(db, task, "security_scanned", details={
            "execution_id": ex_id, "secret_scan": (doc.get("secret_scan") or {}).get("status"),
            "secret_findings": len((doc.get("secret_scan") or {}).get("findings") or []),
            "dependency_scan": (doc.get("dependency_scan") or {}).get("status"),
            "static_analysis": (doc.get("static_analysis") or {}).get("status")})

    def build_test(self, inp: dict, key: str) -> dict:
        def run() -> dict:
            org, ex_id = int(inp["tenant_id"]), int(inp["execution_id"])
            with self.rt.tenant_session(org) as db:
                r = self._run(db, inp)
                existing = svc.get_artifact(db, org, ex_id, CHECKS_KIND)
                if existing is None:
                    ws = self._workspace(r)
                    proposal, _ = self._proposal(db, r)
                    profile, plan_doc = self._profile(r), r.plan_doc
                    task_id, trace, classification = r.task.id, r.ex.trace_id, r.classification
            if existing is None:
                outcome = run_checks(
                    workspace=ws, proposal=proposal, plan_doc=plan_doc, profile=profile, tenant_id=str(org),
                    task_id=task_id, execution_id=ex_id, trace_id=trace, probe=SANDBOX_HOOKS.get("probe"),
                    command_runner=SANDBOX_HOOKS.get("command_runner"), docker=_docker(self.rt.config),
                    cancel_check=self._cancel_check(org, ex_id), sandbox_root=ws.run_dir / "sandbox",
                    static_analysis=SANDBOX_HOOKS.get("static_analysis"),
                    **({"poll_seconds": SANDBOX_HOOKS["poll_seconds"]} if "poll_seconds" in SANDBOX_HOOKS else {}))
                doc = outcome.to_dict()
            with self.rt.tenant_session(org) as db:
                task = lifecycle.load_task_for_update(db, org, int(inp["task_id"]))
                ex = load_executor_execution(db, org, ex_id)
                reason = stop_reason(self.rt, db, org, ex, task, LIVE_STATES)
                if reason is not None:
                    raise StopRun(reason)
                art = existing or svc.put_artifact(
                    db, org=org, task_id=task.id, execution_id=ex_id, kind=CHECKS_KIND, doc=doc,
                    producer="service:engineering-executor", classification=classification if existing is None else "internal",
                    provenance={"profile": (doc.get("profile") or {}).get("id")})
                doc = svc.loads(art.content, {})
                allowed = bool((doc.get("gate") or {}).get("allowed"))
                self._checks_events(db, task, ex_id, doc)
                if allowed and task.journey_state == lifecycle.EXECUTING:
                    lifecycle.transition(db, task, lifecycle.VERIFYING, actor_user_id=None, actor_kind="agent",
                                         operation="verification_started", details={
                                             "execution_id": ex_id, "gate": "allow", "diff_sha256": doc.get("diff_sha256")})
                db.commit()
                return {"checks_ref": svc.artifact_ref(art), "allowed": allowed,
                        "error": None if allowed else self._checks_error(doc)}
        return self._guard(inp, run)

    # -- 6. verify (independent principal, separate containers) -----------------------------------------------------
    def verify(self, inp: dict, key: str) -> dict:
        def run() -> dict:
            org, ex_id = int(inp["tenant_id"]), int(inp["execution_id"])
            with self.rt.tenant_session(org) as db:
                r = self._run(db, inp)
                existing = svc.get_artifact(db, org, ex_id, VERIFICATION_KIND)
                if existing is not None:
                    return {"verification_ref": svc.artifact_ref(existing),
                            "verdict": svc.loads(existing.content, {}).get("verdict")}
                ws = self._workspace(r)
                proposal, pdoc = self._proposal(db, r)
                checks_art = svc.get_artifact(db, org, ex_id, CHECKS_KIND)
                if checks_art is None:
                    raise NonRetryableError("checks_missing")
                checks = svc.loads(checks_art.content, {})
                ws_doc = svc.loads(svc.get_artifact(db, org, ex_id, WORKSPACE_KIND).content, {})
                profile, plan_doc, classification = self._profile(r), r.plan_doc, r.classification
                task_id = r.task.id
            producers = (f"agent:{CODEGEN_AGENT_REF}", CODEGEN_AGENT_REF, f"agent:{CODEGEN_AGENT_ID}", EXECUTOR_PRINCIPAL)
            res = verify_result(
                base_checkout=ws.checkout, diff=proposal.diff, claimed_diff_sha256=pdoc["diff_sha256"],
                base_tree_digest=ws_doc["base_tree_digest"], plan_doc=plan_doc, profile=profile, checks=checks,
                execution_id=ex_id, principal=RESULT_VERIFIER_PRINCIPAL, producer_principals=producers,
                probe=SANDBOX_HOOKS.get("probe"), command_runner=SANDBOX_HOOKS.get("command_runner"),
                docker=_docker(self.rt.config), cancel_check=self._cancel_check(org, ex_id),
                sandbox_root=ws.run_dir / "verifier",
                **({"poll_seconds": SANDBOX_HOOKS["poll_seconds"]} if "poll_seconds" in SANDBOX_HOOKS else {}))
            with self.rt.tenant_session(org) as db:
                task = lifecycle.load_task_for_update(db, org, task_id)
                ex = load_executor_execution(db, org, ex_id)
                reason = stop_reason(self.rt, db, org, ex, task, LIVE_STATES)
                if reason is not None:
                    raise StopRun(reason)
                doc = {**res.to_dict(), "principal": RESULT_VERIFIER_PRINCIPAL, "diff_sha256": proposal.diff_sha256,
                       "producer_principals": list(producers)}
                art = svc.put_artifact(db, org=org, task_id=task_id, execution_id=ex_id, kind=VERIFICATION_KIND, doc=doc,
                                       producer=RESULT_VERIFIER_PRINCIPAL, classification=classification)
                if result_verification(db, org, ex_id) is None:
                    db.add(VerificationRecord(
                        id=str(uuid.uuid4()), organization_id=org, task_id=task_id, execution_id=ex_id, artifact_id=art.id,
                        verifier=res.verifier, verifier_kind=VERIFIER_KIND, subject_digest=_hex(proposal.diff_sha256),
                        verdict=res.verdict if res.verdict in ("pass", "fail") else "error",
                        findings=svc._canon(list(res.findings)),
                        evidence=svc._canon({**res.evidence, "verifier_principal": RESULT_VERIFIER_PRINCIPAL,
                                             "verdict_detail": res.verdict})))
                    db.flush()
                svc.record_once(db, task, "verification_completed", details={
                    "execution_id": ex_id, "verdict": res.verdict, "verifier": res.verifier,
                    "errors": sum(1 for f in res.findings if f.get("severity") == "error"),
                    "diff_sha256": proposal.diff_sha256}, actor_kind="system")
                db.commit()
                return {"verification_ref": svc.artifact_ref(art), "verdict": res.verdict}
        return self._guard(inp, run)

    # -- 7. finalize (apply ONCE to the isolated checkout; no commit, no push) --------------------------------------
    def finalize(self, inp: dict, key: str) -> dict:
        def run() -> dict:
            org, ex_id = int(inp["tenant_id"]), int(inp["execution_id"])
            with self.rt.tenant_session(org) as db:             # replay after a crash that happened AFTER the commit
                existing = svc.get_artifact(db, org, ex_id, RESULT_KIND)
                if existing is not None:
                    return {"result_tree": svc.loads(existing.content, {}).get("result_tree"),
                            "result_ref": svc.artifact_ref(existing)}
            with self.rt.tenant_session(org) as db:
                r = self._run(db, inp, states=frozenset({lifecycle.VERIFYING}), lock=True)
                ver = result_verification(db, org, ex_id)
                if ver is None or ver.verdict != "pass":
                    raise ExecutionRefused("verification_not_passed")
                ws = self._workspace(r)
                proposal, pdoc = self._proposal(db, r)
                if _hex(proposal.diff_sha256) != ver.subject_digest:
                    raise ExecutionRefused("result_digest_mismatch")
                rec = finalize_result(ws, proposal.diff)
                by_path = {c["path"]: c for c in pdoc.get("changes", [])}
                files = [{**f, "plan_step_ids": by_path.get(f["path"], {}).get("plan_step_ids", [])} for f in rec["files"]]
                doc = {"doc_version": "engineering-result/1", "result_tree": rec["result_tree"], "files": files,
                       "diff_sha256": proposal.diff_sha256, "base_commit": rec["base_commit"], "branch": rec["branch"],
                       "committed": False, "pushed": False}
                art = svc.put_artifact(db, org=org, task_id=r.task.id, execution_id=ex_id, kind=RESULT_KIND, doc=doc,
                                       producer="service:engineering-executor", classification=r.classification,
                                       provenance={"plan_digest": r.plan.content_digest})
                svc.record_once(db, r.task, "result_ready", details={
                    "execution_id": ex_id, "result_tree": rec["result_tree"], "diff_sha256": proposal.diff_sha256,
                    "files": len(files), "additions": sum(f["additions"] for f in files),
                    "deletions": sum(f["deletions"] for f in files)})
                if r.ex.status == "running":
                    r.ex.status, r.ex.completed_at, r.ex.error = "succeeded", now_utc(), None
                    r.ex.output_refs = json.dumps([svc.artifact_ref(art)])
                    r.ex.result_digest = proposal.diff_sha256
                    _complete_events(db, org, r.ex, status="succeeded", code=None, stage="finalize")
                db.commit()
                return {"result_tree": rec["result_tree"], "result_ref": svc.artifact_ref(art)}
        return self._guard(inp, run)

    # -- 8. fail ----------------------------------------------------------------------------------------------------
    def fail(self, inp: dict, key: str) -> dict:
        org, execution_id = int(inp["tenant_id"]), int(inp["execution_id"])
        stage = str(inp.get("stage") or "")
        with self.rt.tenant_session(org) as db:
            ex = load_executor_execution(db, org, execution_id)
            remembered = ex.error if ex is not None else None
        code = pick_code(inp.get("error"), remembered)
        finalize_failure(self.rt, org, execution_id, code, stage)
        return {"failed": True, "code": code}


# ---------------------------------------------------------------------------------------------------- advancement
def execution_leases(config: Any) -> dict[str, float]:
    """Per-activity leases above each activity's hard deadline (see engineering_service.analysis_leases)."""
    sandbox = max(p.timeout_seconds for p in PROFILES.values())
    checks = 2 * sandbox + svc.LEASE_MARGIN_SECONDS                     # build + tests, one container start each
    gen = svc.ai_activity_bound(config, config.aurora_ai_codegen_timeout_seconds) + svc.LEASE_MARGIN_SECONDS
    return {"exe.generate": max(svc.DEFAULT_LEASE_SECONDS, gen), "exe.build_test": checks, "exe.verify": checks}


def build_engine(rt: svc.EngineeringRuntime, org: int, *, clock=None, worker_id: str | None = None) -> InProcessWorkflowEngine:
    acts = ExecutionActivities(rt)
    return InProcessWorkflowEngine(
        PgWorkflowHistoryStore(rt.session_factory, str(org)), {EXECUTION_WORKFLOW_NAME: engineering_execution_workflow},
        acts.registry(), worker_id=worker_id or rt.worker_id, clock=clock or rt.clock,
        kill_switches=_KernelKillSwitch(rt.session_factory, rt.kernel_provider),   # fail closed (engine + gateway)
        history_key=svc.history_key(rt.config), lease_seconds=svc.DEFAULT_LEASE_SECONDS,
        activity_leases=execution_leases(rt.config))


def advance_execution(rt: svc.EngineeringRuntime, org: int, execution_id: int, *, clock=None):
    """Start (if needed) and advance the workflow of one execution; handle terminal engine outcomes. Safe to call from the
    API background task AND the worker concurrently (lease + optimistic history append). Returns the engine's result."""
    inp: dict | None = None
    stop_code: str | None = None          # set when the run must be closed instead of advanced
    cancelled = False
    with rt.tenant_session(org) as db:
        ex = load_executor_execution(db, org, execution_id)
        if ex is None or ex.status != "running":
            return None
        task_id = ex.task_id
        task = db.get(Task, task_id)
        if task is None or task.journey_state == lifecycle.CANCELLED:      # the generic task cancel: stop at once
            cancelled = settle_cancelled(db, org, execution_id, stage="advance")
            db.commit()
        elif task.journey_state not in RUNNABLE_STATES:
            stop_code = "task_not_executable"
        else:
            try:
                inp = workflow_input(db, org, ex)
            except ExecutionRefused as exc:
                stop_code = exc.code
    if cancelled:
        after_stop(rt.config, org, task_id, execution_id)
        return None
    if stop_code is not None or inp is None:
        finalize_failure(rt, org, execution_id, stop_code or "execution_request_missing", "advance")
        return None
    engine = build_engine(rt, org, clock=clock)
    iid = instance_id(task_id, execution_id)
    if not engine.store.read(iid):
        try:
            engine.start(iid, EXECUTION_WORKFLOW_NAME, inp, str(org))
        except WorkflowError:
            pass                                                      # a concurrent starter won the race
    res = engine.advance(iid)
    if res.status == AdvanceStatus.HALTED:
        finalize_failure(rt, org, execution_id, "kill_switch_active", "halted")
    elif res.status == AdvanceStatus.FAILED:
        finalize_failure(rt, org, execution_id, "workflow_failed", "workflow")
    elif res.status == AdvanceStatus.FAILED_CLOSED and res.reason.startswith(("HistoryCorruptError", "NonDeterminismError")):
        finalize_failure(rt, org, execution_id, "workflow_integrity_error", "workflow")
    elif res.status == AdvanceStatus.COMPLETED and (res.result or {}).get("status") == "failed":
        finalize_failure(rt, org, execution_id, pick_code((res.result or {}).get("error"), None), "workflow")
    return res


def stage_of(rt: svc.EngineeringRuntime, org: int, task_id: int, execution_id: int) -> str | None:
    """Current workflow stage (pending activity name) for the journey view; None when unknown/unreadable."""
    try:
        engine = build_engine(rt, org)
        iid = instance_id(task_id, execution_id)
        if not engine.store.read(iid):
            return "queued"
        st = engine.state(iid)
        if st.terminal:
            return st.status
        return getattr(st.pending, "name", None)
    except Exception:                                                  # noqa: BLE001 - display only
        return None


def profile_display(profile_id: str | None) -> dict | None:
    try:
        return profile_json(get_profile(profile_id))
    except ProfileUnavailable:
        return None

