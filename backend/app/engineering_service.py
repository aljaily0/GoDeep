"""Engineering Intelligence service layer (AURORA Phase 3; see docs/01-architecture/ai-architecture/ENGINEERING_INTELLIGENCE.md).

One analysis run = one `KernelAgentExecution` (agent `engineering-intelligence`) driven by the durable aurora workflow
`engineering_analysis/1` (`InProcessWorkflowEngine` + `PgWorkflowHistoryStore`). This module supplies:

  * the workflow ACTIVITIES (`EngineeringActivities`): each is idempotent by (execution, artifact kind) or by checking the
    task state before transitioning, so a crash/duplicate delivery never produces a second artifact, event or plan;
  * run intake (`start_run`), engine construction (`build_engine`), advancement and recovery (`advance_execution`);
  * the failure path (`fail_run`): a failed analysis moves the task to FAILED with a stable code - there is NEVER a
    static or fallback plan.

Security properties enforced here (not in the model): every model call goes through the Phase 2 AI Gateway under the
engineering agent principal; the repository is re-authorized (`engineering_repos.provider_for`) at every activity; model
text is stored only after secret redaction; nothing in this module writes into a repository, runs a process or opens a
socket. The model never decides what is inspected beyond the deterministic `InspectionPolicy`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import socket
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from aurora.ai_gateway.contracts import GatewayDenied
from aurora.ai_gateway.gateway import MAX_RETRIES, MAX_RETRY_DELAY
from aurora.contracts import utc_now
from aurora.engineering.agent import (
    AGENT_ID, AGENT_REF, AGENT_VERSION, AgentOutputInvalid, AgentRunContext, EngineeringIntelligenceAgent,
    PROMPTS, parse_inspection_requests)
from aurora.engineering.inspection import ContextCollector, InspectionPolicy, ToolCall
from aurora.engineering.plan_validation import plan_digest, validate_plan
from aurora.engineering.verifier import VERIFIER_ID, VERIFIER_PRINCIPAL, verify_plan
from aurora.engineering.workflow import WORKFLOW_NAME, engineering_analysis_workflow
from aurora.retrieval import Classification
from aurora.workflow import (
    AdvanceStatus, InProcessWorkflowEngine, NonRetryableError, WorkflowError)

from app import task_lifecycle as lifecycle
from app.agent_kernel import redact_payload
from app.ai_gateway_service import _KernelKillSwitch, build_gateway, session_factory_for
from app.config import settings
from app.engineering_repos import RepoAuthError, provider_for
from app.enterprise_core import CURRENT_POLICY_VERSION, append_audit_event, enqueue_outbox_event, set_rls_org
from app.problem import get_correlation_id, get_trace_id
from app.kernel_stores import PgWorkflowHistoryStore
from app.models import (
    EngineeringRepository, ExecutionArtifact, KernelAgentExecution, Task, TaskPlan, TaskStep, VerificationRecord, now_utc)

log = logging.getLogger("ai_business_os.engineering")

REQUEST_KIND = "engineering.request"
INTERPRETATION_KIND = "engineering.interpretation"
CONTEXT_KIND = "engineering.context"
EXECUTION_REQUEST_KIND = "engineering.execution_request"
PLAN_KIND_RE = re.compile(r"^engineering\.plan\.v(\d+)$")
VALIDATOR_PRINCIPAL = "service:engineering-plan-validator"
ARTIFACT_PREFIX = "artifact:"

# Gateway refusals that are worth retrying (infrastructure); every other refusal is a policy decision and final.
RETRYABLE_GATEWAY_CODES = frozenset({"provider_error", "evidence_unavailable", "internal_error"})
# Codes that mean "the analysis itself failed" (status failed); anything else is a refusal by policy (status blocked).
FAILED_CODES = frozenset({"provider_error", "malformed_model_output", "response_too_large", "internal_error",
                          "evidence_unavailable", "model_output_invalid", "plan_validation_failed",
                          "plan_verification_failed", "workflow_failed", "workflow_integrity_error",
                          "attempts_exhausted", "analysis_failed", "task_not_analyzable", "repository_unavailable"})


# --------------------------------------------------------------------------------------------------------- runtime
@dataclass
class EngineeringRuntime:
    """Everything the service needs from the host: a session factory, the kernel (kill switches + manifests) and the
    gateway builder. Tests may inject `gateway_factory`; production builds the real gateway per call."""
    session_factory: Callable[[], Session]
    kernel_provider: Callable[[], Any]
    config: Any = field(default_factory=lambda: settings)
    gateway_factory: Callable[[Session], Any] | None = None
    clock: Callable[[], Any] = utc_now
    worker_id: str = field(default_factory=lambda: f"{socket.gethostname()}:{os.getpid()}")

    def gateway(self, db: Session):
        if self.gateway_factory is not None:
            return self.gateway_factory(db)
        return build_gateway(db, config=self.config, kernel_provider=self.kernel_provider)

    def gateway_for_org(self, org: int):
        """A gateway on the runtime's bind (build_gateway only uses the session's engine to derive its own sessions)."""
        with self.tenant_session(org) as db:
            return self.gateway(db)

    @contextmanager
    def tenant_session(self, org: int) -> Iterator[Session]:
        db = self.session_factory()
        try:
            set_rls_org(db, org)
            yield db
        finally:
            db.close()


def instance_id(task_id: int, execution_id: int) -> str:
    return f"eng:{task_id}:{execution_id}"


def history_key(config: Any = settings) -> bytes:
    return (config.aurora_workflow_history_key or "").encode()


# Activity leases. INVARIANT: a lease outlives the activity's own worst-case run time, so no second worker can take over
# (and re-run) an activity that is still running. Recovery after a real crash waits for the lease to expire.
DEFAULT_LEASE_SECONDS = 300.0
LEASE_MARGIN_SECONDS = 300.0        # pre-dispatch work (normalisation, routing), persistence, container start-up


def ai_activity_bound(config: Any, timeout_seconds: float) -> float:
    """Worst case of one gateway call: every configured provider tried, each with all retries and back-off delays."""
    providers = max(1, len([p for p in str(config.aurora_ai_providers or "").split(",") if p.strip()]))
    return providers * (MAX_RETRIES + 1) * (float(timeout_seconds) + MAX_RETRY_DELAY)


def analysis_leases(config: Any) -> dict[str, float]:
    bound = ai_activity_bound(config, config.aurora_ai_local_timeout_seconds) + LEASE_MARGIN_SECONDS
    return {"eng.interpret": max(DEFAULT_LEASE_SECONDS, bound), "eng.plan": max(DEFAULT_LEASE_SECONDS, bound)}


def build_engine(rt: EngineeringRuntime, org: int, *, clock=None, worker_id: str | None = None) -> InProcessWorkflowEngine:
    acts = EngineeringActivities(rt)
    return InProcessWorkflowEngine(
        PgWorkflowHistoryStore(rt.session_factory, str(org)), {WORKFLOW_NAME: engineering_analysis_workflow},
        acts.registry(), worker_id=worker_id or rt.worker_id, clock=clock or rt.clock,
        kill_switches=_KernelKillSwitch(rt.session_factory, rt.kernel_provider),   # fail closed (engine + gateway)
        history_key=history_key(rt.config), lease_seconds=DEFAULT_LEASE_SECONDS, activity_leases=analysis_leases(rt.config))


# ----------------------------------------------------------------------------------------------------- small helpers
def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def loads(raw: str | None, default: Any = None) -> Any:
    try:
        return json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default


def artifact_ref(a: ExecutionArtifact) -> str:
    return ARTIFACT_PREFIX + a.id


def get_artifact(db: Session, org: int, execution_id: int, kind: str) -> ExecutionArtifact | None:
    return db.execute(select(ExecutionArtifact).where(
        ExecutionArtifact.organization_id == org, ExecutionArtifact.execution_id == execution_id,
        ExecutionArtifact.kind == kind)).scalar_one_or_none()


def put_artifact(db: Session, *, org: int, task_id: int, execution_id: int, kind: str, doc: Any, producer: str,
                 classification: str = "internal", provenance: dict | None = None) -> ExecutionArtifact:
    """Insert-if-absent (UNIQUE(execution_id, kind)): a retry or duplicate delivery returns the existing artifact."""
    existing = get_artifact(db, org, execution_id, kind)
    if existing is not None:
        return existing
    content = _canon(doc)
    art = ExecutionArtifact(
        id=str(uuid.uuid4()), organization_id=org, task_id=task_id, execution_id=execution_id, kind=kind,
        media_type="application/json", content=content, size_bytes=len(content.encode()),
        sha256=hashlib.sha256(content.encode()).hexdigest(), classification=classification, producer=producer,
        provenance=_canon(provenance or {}))
    try:
        with db.begin_nested():
            db.add(art)
            db.flush()
    except IntegrityError:                       # lost a race with a concurrent identical delivery
        existing = get_artifact(db, org, execution_id, kind)
        if existing is None:
            raise
        return existing
    return art


def _event_exists(db: Session, task: Task, operation: str, **match: Any) -> bool:
    for ev in lifecycle.list_events(db, task.company_id, task.id):
        if ev.operation == operation:
            details = loads(ev.details, {})
            if all(details.get(k) == v for k, v in match.items()):
                return True
    return False


def record_once(db: Session, task: Task, operation: str, *, details: dict, actor_user_id: int | None = None,
                actor_kind: str = "agent", reason: str = "", match: tuple[str, ...] = ("execution_id",)) -> bool:
    """record_event unless the same operation was already recorded for the same key(s) (idempotent activities)."""
    if _event_exists(db, task, operation, **{k: details.get(k) for k in match}):
        return False
    lifecycle.record_event(db, task, operation=operation, actor_user_id=actor_user_id, actor_kind=actor_kind,
                           details=details, reason=reason)
    return True


def _classification(repo_classification: str) -> Classification:
    return Classification[(repo_classification or "internal").upper()]


def plan_versions_for_task(db: Session, org: int, task_id: int) -> int:
    """Highest plan version known for the task, counting plan artifacts that are not persisted yet."""
    best = db.execute(select(TaskPlan.version).where(TaskPlan.organization_id == org, TaskPlan.task_id == task_id)
                      .order_by(TaskPlan.version.desc()).limit(1)).scalar() or 0
    for kind in db.execute(select(ExecutionArtifact.kind).where(
            ExecutionArtifact.organization_id == org, ExecutionArtifact.task_id == task_id,
            ExecutionArtifact.kind.like("engineering.plan.v%"))).scalars():
        m = PLAN_KIND_RE.match(kind)
        if m:
            best = max(best, int(m.group(1)))
    return best


def plan_artifacts_of(db: Session, org: int, execution_id: int) -> list[tuple[int, ExecutionArtifact]]:
    out = []
    for a in db.execute(select(ExecutionArtifact).where(
            ExecutionArtifact.organization_id == org, ExecutionArtifact.execution_id == execution_id,
            ExecutionArtifact.kind.like("engineering.plan.v%"))).scalars():
        m = PLAN_KIND_RE.match(a.kind)
        if m:
            out.append((int(m.group(1)), a))
    return sorted(out, key=lambda t: t[0])


def find_plan_artifact(db: Session, org: int, task_id: int, version: int) -> ExecutionArtifact | None:
    return db.execute(select(ExecutionArtifact).where(
        ExecutionArtifact.organization_id == org, ExecutionArtifact.task_id == task_id,
        ExecutionArtifact.kind == f"engineering.plan.v{version}")).scalars().first()


def find_artifact_by_task(db: Session, org: int, task_id: int, kind: str) -> ExecutionArtifact | None:
    return db.execute(select(ExecutionArtifact).where(
        ExecutionArtifact.organization_id == org, ExecutionArtifact.task_id == task_id,
        ExecutionArtifact.kind == kind).order_by(ExecutionArtifact.created_at.desc())).scalars().first()


def context_snapshot(art: ExecutionArtifact) -> tuple[dict, dict]:
    doc = loads(art.content, {})
    return doc.get("snapshot", {}), doc.get("excerpts", {})


def revision_label(snapshot_revision: dict) -> str | None:
    if snapshot_revision.get("commit"):
        return snapshot_revision["commit"]
    return f"content:{snapshot_revision['content_hash']}" if snapshot_revision.get("content_hash") else None


def revision_matches(recorded: dict, current: dict) -> bool:
    """Same repository state: the commit (when known) AND the content hash (when both were computed) must agree."""
    if (recorded.get("commit") or None) != (current.get("commit") or None):
        return False
    if recorded.get("content_hash") and current.get("content_hash"):
        return recorded["content_hash"] == current["content_hash"]
    return recorded.get("content_hash") == current.get("content_hash") or not (
        recorded.get("content_hash") or current.get("content_hash"))


# ------------------------------------------------------------------------------------------------------------ intake
def start_run(db: Session, *, org: int, task: Task, repo: EngineeringRepository, user_id: int, title: str,
              request_text: str, revision: dict, revision_attempt: int = 0, feedback: list[str] | None = None,
              redactions: int = 0) -> KernelAgentExecution:
    """Stage one analysis run in the CALLER's transaction: execution row, request artifact, audit + outbox. The caller
    commits, then schedules `advance_execution` (the worker recovers it if that never happens)."""
    ex = KernelAgentExecution(
        organization_id=org, task_id=task.id, agent_id=AGENT_ID, agent_version=AGENT_VERSION, status="running",
        trace_id=get_trace_id() or uuid.uuid4().hex, requested_by_kind="user", requested_by_id=str(user_id),
        policy_version=CURRENT_POLICY_VERSION, correlation_id=(get_correlation_id() or "")[:64] or None)
    db.add(ex)
    db.flush()
    ex.workflow_instance_id = instance_id(task.id, ex.id)
    doc = {"doc_version": "engineering-request/1", "title": title, "request_text": request_text,
           "repository": {"id": repo.id, "name": repo.name, "provider": repo.provider,
                          "classification": repo.classification},
           "revision": revision, "revision_attempt": revision_attempt, "feedback": list(feedback or []),
           "redactions": redactions, "requested_by": user_id}
    put_artifact(db, org=org, task_id=task.id, execution_id=ex.id, kind=REQUEST_KIND, doc=doc,
                 producer=f"user:{user_id}", classification=repo.classification)
    append_audit_event(db, org, user_id, "engineering.analysis.started", "agent_execution", ex.id,
                       {"task_id": task.id, "execution_id": ex.id, "agent": AGENT_REF, "trace_id": ex.trace_id,
                        "repository_id": repo.id, "revision_attempt": revision_attempt})
    enqueue_outbox_event(db, org, "aurora.agent.execution.started.v1", "agent_execution", ex.id,
                         {"execution_id": ex.id, "organization_id": org, "task_id": task.id, "agent_id": AGENT_ID,
                          "agent_version": AGENT_VERSION, "trace_id": ex.trace_id, "requested_by": f"user:{user_id}"})
    return ex


def workflow_input(db: Session, org: int, ex: KernelAgentExecution) -> dict:
    req = loads(get_artifact(db, org, ex.id, REQUEST_KIND).content, {})
    return {"tenant_id": str(org), "task_id": ex.task_id, "execution_id": ex.id, "trace_id": ex.trace_id,
            "repository_id": req["repository"]["id"],
            "request_hash": hashlib.sha256(req["request_text"].encode()).hexdigest(),
            "revision_attempt": req.get("revision_attempt", 0), "feedback": list(req.get("feedback", []))}


# --------------------------------------------------------------------------------------------------------- failures
def _status_for(code: str) -> str:
    return "failed" if code in FAILED_CODES else "blocked"


def fail_run(db: Session, org: int, execution_id: int, code: str, stage: str) -> bool:
    """Terminal failure of one run (idempotent): task -> FAILED (via ANALYZING when it never started), execution
    failed/blocked with the stable code. Caller commits. Returns True when it changed anything."""
    ex = db.get(KernelAgentExecution, execution_id)
    if ex is None or ex.organization_id != org or ex.status != "running":
        return False
    task = lifecycle.load_task_for_update(db, org, ex.task_id)
    code = (code or ex.error or "analysis_failed")[:100]
    ex.status, ex.error, ex.completed_at = _status_for(code), code, now_utc()
    if task is not None and task.journey_state in (lifecycle.CREATED, lifecycle.ANALYZING, lifecycle.PLANNING):
        details = {"execution_id": ex.id, "stage": stage, "code": code, "agent": AGENT_REF}
        if task.journey_state == lifecycle.CREATED:
            lifecycle.transition(db, task, lifecycle.ANALYZING, actor_user_id=None, actor_kind="agent",
                                 operation="analysis_started", details={**details, "failed_before_start": True})
        lifecycle.transition(db, task, lifecycle.FAILED, actor_user_id=None, actor_kind="agent",
                             operation="analysis_failed", reason=code, details=details)
    append_audit_event(db, org, None, "engineering.analysis.failed", "agent_execution", ex.id,
                       {"task_id": ex.task_id, "execution_id": ex.id, "code": code, "stage": stage, "status": ex.status})
    enqueue_outbox_event(db, org, "aurora.agent.execution.completed.v1", "agent_execution", ex.id,
                         {"execution_id": ex.id, "organization_id": org, "task_id": ex.task_id, "agent_id": AGENT_ID,
                          "status": ex.status, "code": code, "trace_id": ex.trace_id})
    db.flush()
    return True


def finalize_failure(rt: EngineeringRuntime, org: int, execution_id: int, code: str, stage: str) -> None:
    with rt.tenant_session(org) as db:
        if fail_run(db, org, execution_id, code, stage):
            db.commit()


def _remember_error(rt: EngineeringRuntime, org: int, execution_id: int, code: str) -> None:
    """The engine only records the exception TYPE of a failed activity, so the stable code is written to the run row first."""
    try:
        with rt.tenant_session(org) as db:
            ex = db.get(KernelAgentExecution, execution_id)
            if ex is not None and ex.organization_id == org and ex.status == "running":
                ex.error = code[:100]
                db.commit()
    except Exception:                                                  # noqa: BLE001 - best effort
        log.warning("could not record engineering error code", exc_info=True)


# ------------------------------------------------------------------------------------------------------- activities
class EngineeringActivities:
    """The activities of `engineering_analysis/1`. Each takes (input, idempotency_key) and returns a JSON dict."""

    def __init__(self, rt: EngineeringRuntime) -> None:
        self.rt = rt

    def registry(self) -> dict[str, Callable[[dict, str], dict]]:
        return {"eng.mark_analyzing": self.mark_analyzing, "eng.interpret": self.interpret,
                "eng.collect_context": self.collect_context, "eng.plan": self.plan,
                "eng.persist_plan": self.persist_plan, "eng.verify_plan": self.verify_plan,
                "eng.await_approval": self.await_approval, "eng.fail": self.fail}

    # -- shared -------------------------------------------------------------------------------------------------
    def _guard(self, inp: dict, fn: Callable[[], dict]) -> dict:
        org, execution_id = int(inp["tenant_id"]), int(inp["execution_id"])
        try:
            return fn()
        except NonRetryableError:
            raise
        except GatewayDenied as exc:
            _remember_error(self.rt, org, execution_id, exc.code)
            if exc.code in RETRYABLE_GATEWAY_CODES:
                raise RuntimeError(exc.code) from None
            raise NonRetryableError(exc.code) from None
        except AgentOutputInvalid:
            _remember_error(self.rt, org, execution_id, "model_output_invalid")
            raise NonRetryableError("model_output_invalid") from None
        except RepoAuthError as exc:
            _remember_error(self.rt, org, execution_id, exc.code)
            raise NonRetryableError(exc.code) from None

    def _load(self, db: Session, inp: dict, *, lock: bool = False):
        org, task_id, execution_id = int(inp["tenant_id"]), int(inp["task_id"]), int(inp["execution_id"])
        ex = db.get(KernelAgentExecution, execution_id)
        if ex is None or ex.organization_id != org or ex.task_id != task_id or ex.agent_id != AGENT_ID:
            raise NonRetryableError("execution_not_found")
        task = (lifecycle.load_task_for_update(db, org, task_id) if lock else
                db.execute(select(Task).where(Task.id == task_id, Task.company_id == org)).scalar_one_or_none())
        if task is None:
            raise NonRetryableError("task_not_found")
        return org, task, ex

    def _repo(self, db: Session, org: int, inp: dict) -> tuple[EngineeringRepository, Any]:
        row = db.get(EngineeringRepository, int(inp["repository_id"]))
        provider = provider_for(row, self.rt.config, organization_id=org)       # re-authorized at EVERY activity
        return row, provider

    def _agent_context(self, task: Task, ex: KernelAgentExecution, repo: EngineeringRepository, req: dict) -> AgentRunContext:
        return AgentRunContext(
            tenant_id=str(ex.organization_id), task_id=task.id, execution_id=str(ex.id), trace_id=ex.trace_id,
            request_text=req["request_text"], declared_classification=_classification(repo.classification),
            requested_by=f"user:{ex.requested_by_id}")

    # -- 1. mark_analyzing ----------------------------------------------------------------------------------------
    def mark_analyzing(self, inp: dict, key: str) -> dict:
        def run() -> dict:
            with self.rt.tenant_session(int(inp["tenant_id"])) as db:
                org, task, ex = self._load(db, inp, lock=True)
                if ex.status != "running":
                    raise NonRetryableError("execution_not_running")
                details = {"execution_id": ex.id, "agent": AGENT_REF, "trace_id": ex.trace_id}
                if task.journey_state == lifecycle.CREATED:
                    lifecycle.transition(db, task, lifecycle.ANALYZING, actor_user_id=None, actor_kind="agent",
                                         operation="analysis_started", details=details)
                elif task.journey_state in (lifecycle.ANALYZING, lifecycle.PLANNING):
                    record_once(db, task, "analysis_started", details=details)
                else:
                    raise NonRetryableError("task_not_analyzable")
                db.commit()
            return {}
        return self._guard(inp, run)

    # -- 2. interpret ---------------------------------------------------------------------------------------------
    def interpret(self, inp: dict, key: str) -> dict:
        def run() -> dict:
            org = int(inp["tenant_id"])
            with self.rt.tenant_session(org) as db:
                _, task, ex = self._load(db, inp)
                existing = get_artifact(db, org, ex.id, INTERPRETATION_KIND)
                if existing is not None:                              # no second model call after a crash
                    return {"interpretation_ref": artifact_ref(existing)}
                repo, provider = self._repo(db, org, inp)
                req = loads(get_artifact(db, org, ex.id, REQUEST_KIND).content, {})
                col = ContextCollector(provider, InspectionPolicy(), clock=self.rt.clock)
                col.run(ToolCall("repo_metadata", {}, "overview"), requested_by="system")
                overview = {"repository": provider.describe(), "revision": col.revision_info.to_dict(),
                            "metadata": [col.excerpts[i] for i in col.evidence if i in col.excerpts]}
                ctx = self._agent_context(task, ex, repo, req)
                classification = repo.classification
            interpretation = EngineeringIntelligenceAgent(self.rt.gateway_for_org(org), timeout_seconds=float(self.rt.config.aurora_ai_local_timeout_seconds)).interpret(ctx, overview)
            prov = interpretation.pop("provenance", {})
            rules: dict[str, int] = {}
            doc = redact_payload(interpretation, rules) | {"provenance": prov}
            with self.rt.tenant_session(org) as db:
                art = put_artifact(db, org=org, task_id=ctx.task_id, execution_id=int(ctx.execution_id),
                                   kind=INTERPRETATION_KIND, doc=doc, producer=AGENT_REF, classification=classification,
                                   provenance=prov)
                db.commit()
                return {"interpretation_ref": artifact_ref(art)}
        return self._guard(inp, run)

    # -- 3. collect_context ---------------------------------------------------------------------------------------
    def collect_context(self, inp: dict, key: str) -> dict:
        def run() -> dict:
            org = int(inp["tenant_id"])
            with self.rt.tenant_session(org) as db:
                _, task, ex = self._load(db, inp, lock=True)
                existing = get_artifact(db, org, ex.id, CONTEXT_KIND)
                if existing is not None:
                    snap, _ = context_snapshot(existing)
                    return {"context_ref": artifact_ref(existing), "evidence_count": len(snap.get("evidence", []))}
                repo, provider = self._repo(db, org, inp)
                interp = loads(get_artifact(db, org, ex.id, INTERPRETATION_KIND).content, {})
                col = ContextCollector(provider, InspectionPolicy(), clock=self.rt.clock)
                col.baseline()
                calls, rejected = parse_inspection_requests(interp)
                for call in calls:
                    col.run(call, requested_by="agent")
                for r in rejected:                                          # unparseable request: recorded as a denial
                    col.run(ToolCall(r["tool"], {"_args_json_invalid": True}, r["reason"]), requested_by="agent")
                snap = col.snapshot()
                doc = {"doc_version": "engineering-context/1", "snapshot": snap, "excerpts": dict(col.excerpts),
                       "rejected_requests": rejected,
                       "repository": {"id": repo.id, "name": repo.name, "classification": repo.classification}}
                art = put_artifact(db, org=org, task_id=task.id, execution_id=ex.id, kind=CONTEXT_KIND, doc=doc,
                                   producer="service:engineering-context-collector",
                                   classification=repo.classification,
                                   provenance={"revision": snap["revision"], "sanitization": snap["sanitization"]})
                record_once(db, task, "context_collected", details={
                    "execution_id": ex.id, "evidence_count": len(snap["evidence"]), "context_artifact": art.id,
                    "tool_calls": len(snap["invocations"]), "revision": revision_label(snap["revision"])})
                db.commit()
                return {"context_ref": artifact_ref(art), "evidence_count": len(snap["evidence"])}
        return self._guard(inp, run)

    # -- 4. plan --------------------------------------------------------------------------------------------------
    def plan(self, inp: dict, key: str) -> dict:
        def run() -> dict:
            org = int(inp["tenant_id"])
            attempt = int(inp.get("attempt") or 1)
            with self.rt.tenant_session(org) as db:
                _, task, ex = self._load(db, inp)
                existing = plan_artifacts_of(db, org, ex.id)
                if len(existing) >= attempt:                       # this attempt already produced its plan
                    ver, art = existing[attempt - 1]
                    val = get_artifact(db, org, ex.id, f"engineering.validation.v{ver}")
                    report = loads(val.content, {}).get("report", {}) if val else {}
                    return {"plan_ref": artifact_ref(art), "plan_digest": plan_digest(loads(art.content, {})),
                            "valid": bool(report.get("valid")), "attempt": attempt}
                repo, provider = self._repo(db, org, inp)
                req = loads(get_artifact(db, org, ex.id, REQUEST_KIND).content, {})
                interp = loads(get_artifact(db, org, ex.id, INTERPRETATION_KIND).content, {})
                snap, excerpts = context_snapshot(get_artifact(db, org, ex.id, CONTEXT_KIND))
                collector = ContextCollector.restore(provider, InspectionPolicy(), snap, excerpts)
                feedback = [str(f) for f in (inp.get("feedback") or [])]
                if inp.get("feedback_from") and existing:
                    prev_ver = existing[-1][0]
                    prev = get_artifact(db, org, ex.id, f"engineering.validation.v{prev_ver}")
                    for issue in loads(prev.content, {}).get("report", {}).get("issues", []) if prev else []:
                        if issue.get("severity") == "error":
                            feedback.append(f"{issue.get('code')}: {issue.get('path')}: {issue.get('message')}")
                ctx = self._agent_context(task, ex, repo, req)
                classification = repo.classification
                known = set(collector.evidence)
            plan = EngineeringIntelligenceAgent(self.rt.gateway_for_org(org), timeout_seconds=float(self.rt.config.aurora_ai_local_timeout_seconds)).plan(
                ctx, interp, collector, feedback=feedback)
            prov = plan.pop("provenance", {})
            rules: dict[str, int] = {}
            doc = redact_payload(plan, rules) | {"provenance": prov}
            with self.rt.tenant_session(org) as db:
                report = validate_plan(doc, expected_tenant=str(org), expected_task_id=ctx.task_id,
                                       plan_tenant=str(org), plan_task_id=ctx.task_id, known_evidence_ids=known)
                version = plan_versions_for_task(db, org, ctx.task_id) + 1
                art = put_artifact(db, org=org, task_id=ctx.task_id, execution_id=int(ctx.execution_id),
                                   kind=f"engineering.plan.v{version}", doc=doc, producer=AGENT_REF,
                                   classification=classification, provenance=prov)
                put_artifact(db, org=org, task_id=ctx.task_id, execution_id=int(ctx.execution_id),
                             kind=f"engineering.validation.v{version}",
                             doc={"version": version, "attempt": attempt, "report": report.to_dict(),
                                  "redactions": sum(rules.values())},
                             producer=VALIDATOR_PRINCIPAL, classification=classification)
                db.commit()
                return {"plan_ref": artifact_ref(art), "plan_digest": report.plan_digest, "valid": report.valid,
                        "attempt": attempt}
        return self._guard(inp, run)

    # -- 5. persist_plan ------------------------------------------------------------------------------------------
    def persist_plan(self, inp: dict, key: str) -> dict:
        def run() -> dict:
            org = int(inp["tenant_id"])
            with self.rt.tenant_session(org) as db:
                _, task, ex = self._load(db, inp, lock=True)
                last: dict | None = None
                for version, art in plan_artifacts_of(db, org, ex.id):
                    doc = loads(art.content, {})
                    digest = plan_digest(doc)
                    val = get_artifact(db, org, ex.id, f"engineering.validation.v{version}")
                    valid = bool(loads(val.content, {}).get("report", {}).get("valid")) if val else False
                    row = db.execute(select(TaskPlan).where(
                        TaskPlan.organization_id == org, TaskPlan.task_id == task.id, TaskPlan.version == version)
                    ).scalar_one_or_none()
                    if row is None:
                        prov = doc.get("provenance", {})
                        steps = [{"title": s["title"], "description": s["description"], "role": "",
                                  "depends_on": s["depends_on"], **{k: v for k, v in s.items() if k not in (
                                      "title", "description", "depends_on")}} for s in doc.get("steps", [])]
                        row = lifecycle.save_plan(
                            db, task, steps or [{"title": "(no steps)"}], "engineering_agent", summary=doc.get("objective", ""),
                            model_ref=f"{prov.get('provider')}/{prov.get('model')}"[:200],
                            prompt_ref=f"{AGENT_ID}/plan@{PROMPTS['plan'].version}#{PROMPTS['plan'].digest[:12]}",
                            details=doc, content_digest=digest)
                        if row.version != version:
                            raise NonRetryableError("plan_version_conflict")
                        record_once(db, task, "plan_proposed", match=("execution_id", "plan_version"), details={
                            "execution_id": ex.id, "plan_version": version, "plan_digest": digest,
                            "plan_artifact": art.id})
                        row.status = "validated" if valid else "invalid"
                        record_once(db, task, "plan_validated", match=("execution_id", "plan_version"), details={
                            "execution_id": ex.id, "plan_version": version, "plan_digest": digest, "valid": valid})
                    last = {"plan_id": row.id, "plan_version": version, "plan_digest": digest, "valid": valid}
                if last is None:
                    raise NonRetryableError("plan_missing")
                db.commit()
                return last
        return self._guard(inp, run)

    # -- 6. verify_plan (independent verifier) ----------------------------------------------------------------------
    def verify_plan(self, inp: dict, key: str) -> dict:
        def run() -> dict:
            org = int(inp["tenant_id"])
            version = int(inp["plan_version"])
            with self.rt.tenant_session(org) as db:
                _, task, ex = self._load(db, inp, lock=True)
                art = get_artifact(db, org, ex.id, f"engineering.plan.v{version}")
                row = db.execute(select(TaskPlan).where(TaskPlan.organization_id == org, TaskPlan.task_id == task.id,
                                                        TaskPlan.version == version)).scalar_one_or_none()
                if art is None or row is None:
                    raise NonRetryableError("plan_missing")
                doc = loads(art.content, {})
                digest = plan_digest(doc)
                prior = db.execute(select(VerificationRecord).where(
                    VerificationRecord.organization_id == org, VerificationRecord.task_id == task.id,
                    VerificationRecord.execution_id == ex.id, VerificationRecord.verifier_kind == "engineering_plan",
                    VerificationRecord.subject_digest == digest)).scalars().first()
                if prior is not None:
                    return {"verdict": prior.verdict}
                if digest != row.content_digest:
                    raise NonRetryableError("plan_integrity_error")
                repo, provider = self._repo(db, org, inp)
                snap, _ = context_snapshot(get_artifact(db, org, ex.id, CONTEXT_KIND))
                outcome = verify_plan(
                    doc, provider=provider, evidence={e["id"]: e for e in snap.get("evidence", [])},
                    excerpts_digest=snap.get("excerpt_digests", {}), expected_revision=revision_label(snap["revision"]),
                    tenant_id=str(org), task_id=task.id, plan_tenant_id=str(org), plan_task_id=task.id)
                db.add(VerificationRecord(
                    id=str(uuid.uuid4()), organization_id=org, task_id=task.id, execution_id=ex.id, artifact_id=art.id,
                    verifier=outcome.verifier, verifier_kind="engineering_plan", subject_digest=outcome.subject_digest,
                    verdict=outcome.verdict, findings=_canon(list(outcome.findings)),
                    evidence=_canon({**outcome.evidence, "verifier_principal": VERIFIER_PRINCIPAL,
                                     "plan_version": version})))
                db.flush()
                record_once(db, task, "plan_verified", match=("execution_id", "plan_version"), details={
                    "execution_id": ex.id, "plan_version": version, "plan_digest": digest, "verdict": outcome.verdict,
                    "verifier": outcome.verifier}, actor_kind="system")
                db.commit()
                return {"verdict": outcome.verdict}
        return self._guard(inp, run)

    # -- 7. await_approval ------------------------------------------------------------------------------------------
    def await_approval(self, inp: dict, key: str) -> dict:
        def run() -> dict:
            org = int(inp["tenant_id"])
            version = int(inp["plan_version"])
            with self.rt.tenant_session(org) as db:
                _, task, ex = self._load(db, inp, lock=True)
                row = db.execute(select(TaskPlan).where(TaskPlan.organization_id == org, TaskPlan.task_id == task.id,
                                                        TaskPlan.version == version)).scalar_one_or_none()
                verified = db.execute(select(VerificationRecord).where(
                    VerificationRecord.organization_id == org, VerificationRecord.task_id == task.id,
                    VerificationRecord.verifier_kind == "engineering_plan",
                    VerificationRecord.subject_digest == (row.content_digest if row else ""),
                    VerificationRecord.verdict == "pass")).scalars().first()
                if row is None or row.status != "validated" or verified is None:
                    raise NonRetryableError("plan_not_ready")           # never ask for approval of an unverified plan
                if task.journey_state in (lifecycle.ANALYZING, lifecycle.PLANNING):
                    lifecycle.transition(db, task, lifecycle.AWAITING_APPROVAL, actor_user_id=None, actor_kind="agent",
                                         operation="plan_ready", details={
                                             "execution_id": ex.id, "plan_version": version,
                                             "plan_digest": row.content_digest})
                elif task.journey_state != lifecycle.AWAITING_APPROVAL:
                    raise NonRetryableError("task_not_analyzable")
                if ex.status == "running":
                    ex.status, ex.completed_at, ex.error = "succeeded", now_utc(), None
                    art = get_artifact(db, org, ex.id, f"engineering.plan.v{version}")
                    ex.output_refs = json.dumps([artifact_ref(art)] if art else [])
                    ex.result_digest = "sha256:" + row.content_digest
                    append_audit_event(db, org, None, "engineering.analysis.completed", "agent_execution", ex.id,
                                       {"task_id": task.id, "execution_id": ex.id, "plan_version": version,
                                        "plan_digest": row.content_digest})
                    enqueue_outbox_event(db, org, "aurora.agent.execution.completed.v1", "agent_execution", ex.id, {
                        "execution_id": ex.id, "organization_id": org, "task_id": task.id, "agent_id": AGENT_ID,
                        "status": "succeeded", "result_digest": ex.result_digest, "trace_id": ex.trace_id})
                db.commit()
            return {}
        return self._guard(inp, run)

    # -- 8. fail ----------------------------------------------------------------------------------------------------
    def fail(self, inp: dict, key: str) -> dict:
        org, execution_id = int(inp["tenant_id"]), int(inp["execution_id"])
        stage = str(inp.get("stage") or "")
        code = {"validation": "plan_validation_failed", "verification": "plan_verification_failed"}.get(stage)
        if code is None:
            with self.rt.tenant_session(org) as db:
                ex = db.get(KernelAgentExecution, execution_id)
                code = (ex.error if ex is not None and ex.error else None) or str(inp.get("error") or "analysis_failed")
        with self.rt.tenant_session(org) as db:
            fail_run(db, org, execution_id, code, stage)
            db.commit()
        return {"failed": True, "code": code}


# ---------------------------------------------------------------------------------------------------- advancement
def advance_execution(rt: EngineeringRuntime, org: int, execution_id: int, *, clock=None):
    """Start (if needed) and advance the workflow of one run; handle terminal engine outcomes. Safe to call from the API
    background task AND the worker concurrently (lease + optimistic history append); returns the engine's AdvanceResult."""
    with rt.tenant_session(org) as db:
        ex = db.get(KernelAgentExecution, execution_id)
        if ex is None or ex.organization_id != org or ex.agent_id != AGENT_ID or ex.status != "running":
            return None
        inp = workflow_input(db, org, ex)
        iid = instance_id(ex.task_id, ex.id)
    engine = build_engine(rt, org, clock=clock)
    if not engine.store.read(iid):
        try:
            engine.start(iid, WORKFLOW_NAME, inp, str(org))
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
        finalize_failure(rt, org, execution_id, (res.result or {}).get("error") or "analysis_failed", "workflow")
    return res


def stage_of(rt: EngineeringRuntime, org: int, task_id: int, execution_id: int) -> str | None:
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
