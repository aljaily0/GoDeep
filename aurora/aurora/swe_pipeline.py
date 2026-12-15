"""Software Engineering Center pipeline (ADR-0009): localize -> repair -> validate -> gate.

Agentless-style fixed pipeline. Kernel code selects every step; the coding worker only fills the
single "repair" slot and its output is untrusted. Every filesystem / process / worker side effect
goes through the governed ``ToolGateway`` under an ``ExecutionGuard`` session (budgets, kill
switch, taint, events). The result is a signed ``GateDecision`` + an ``EvidenceBundle``; the
pipeline never merges, pushes or deploys (``evaluate_delivery`` only *decides* what is permitted).
"""
from __future__ import annotations

import asyncio
import hashlib
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping
from uuid import uuid4

from .agent_contract import (
    AgentExecutionContext, AgentManifest, AgentRequest, AutonomyLevel, EventType,
    ExecutionLimits, FailureMode,
)
from .execution import HumanApproval, HumanApprovalGate
from .execution_guard import ExecutionGuard, GuardSession, GuardViolation
from .platform_registry import RegistryError
from .principals import is_agent_principal, normalize_principal
from .swe_contract import (
    EvidenceBundle, EvidenceItem, LocalizationResult, PatchProposal, WorkOrder, WorkerOutcome,
    WorkerStatus,
)
from .swe_localize import localize
from .swe_patch import (
    PatchError, UnsafePath, apply_diff, parse_unified_diff, resolve_inside, snapshot_tree, tree_digest,
)
from .swe_verifiers import (
    ALL_VERIFIER_IDS, DEFAULT_REQUIRED_L1, DEFAULT_REQUIRED_L2, TestRunner, VerificationContext,
    VERIFIER_PRINCIPAL, build_verifiers, policy_check,
)
from .swe_workers import CodingWorker, WorkerContext
from .taint import Provenance, Tainted, declassify, declassify_allowance, untrusted, user
from .tool_gateway import ToolDefinition, ToolGateway
from .trust import GateDecision, TrustGate, Verdict, VerificationRequest, VerifierResult

SWE_AGENT_ID = "swe_center"
SWE_AGENT_VERSION = "0.2.0"
SWE_POLICY_VERSION = "swe-policy/v1"
TOOL_SNAPSHOT = "swe_snapshot"
TOOL_LOCALIZE = "swe_localize"
TOOL_READ = "swe_read_file"
TOOL_REPAIR = "swe_repair"
TOOL_POLICY = "swe_policy_check"
TOOL_APPLY = "swe_apply_patch"
TOOL_TESTS = "swe_run_tests"
TOOL_STATIC = "swe_static_analysis"
SWE_TOOL_NAMES = (TOOL_SNAPSHOT, TOOL_LOCALIZE, TOOL_READ, TOOL_REPAIR, TOOL_POLICY, TOOL_APPLY,
                  TOOL_TESTS, TOOL_STATIC)
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,63}$")
MAX_CONTEXT_FILES = 6
MAX_CONTEXT_FILE_CHARS = 16_000


def swe_center_manifest(version: str = SWE_AGENT_VERSION) -> AgentManifest:
    """Manifest of the kernel-side pipeline agent. Max autonomy L2 (branch + PR); orders above
    L2 are rejected by the WorkOrder contract. Registering / approving / activating it is a
    human act (ManifestRegistry separation of duties)."""
    return AgentManifest(
        id=SWE_AGENT_ID, name="Software Engineering Center pipeline", version=version,
        domain="software", description="Deterministic localize/repair/validate pipeline; "
        "coding workers are untrusted pluggable adapters.",
        tool_permissions=list(SWE_TOOL_NAMES), autonomy_level=AutonomyLevel.L2,
        max_autonomy_level=AutonomyLevel.L2,
        resource_limits=ExecutionLimits(max_steps=60, max_depth=1, timeout_seconds=900,
                                        cost_budget=1.0),
        timeout_seconds=900)


# ------------------------------------------------------------------ tools
class _Tool:
    name = ""
    description = ""
    security: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()

    def __init__(self, box: "SweToolbox") -> None:
        self.box = box

    def definition(self) -> ToolDefinition:
        return ToolDefinition(name=self.name, version="1", description=self.description,
                              security_relevant_args=self.security, path_args=self.paths)


class _SnapshotTool(_Tool):
    name, description = TOOL_SNAPSHOT, "Copy a repository into a fresh sandbox work area"
    paths = ("repo_path",)

    def call(self, repo_path: str, run_id: str) -> dict[str, Any]:
        return self.box.snapshot(repo_path, run_id)


class _LocalizeTool(_Tool):
    name, description = TOOL_LOCALIZE, "Deterministic localization from failure output"
    paths = ("base_dir",)

    def call(self, base_dir: str, failure_output: str) -> dict[str, Any]:
        base = self.box.inside_workspace(base_dir)
        return localize(failure_output, base).model_dump(mode="json")


class _ReadTool(_Tool):
    name, description = TOOL_READ, "Read one text file from the snapshot"
    paths = ("base_dir", "path")

    def call(self, base_dir: str, path: str) -> str:
        base = self.box.inside_workspace(base_dir)
        target = resolve_inside(base, path)
        if not target.is_file() or target.is_symlink():
            raise FileNotFoundError("not a regular file")
        return target.read_bytes()[: MAX_CONTEXT_FILE_CHARS * 4].decode(
            "utf-8", errors="replace")[:MAX_CONTEXT_FILE_CHARS]


class _RepairTool(_Tool):
    name, description = TOOL_REPAIR, "Invoke the registered (untrusted) coding worker"
    security = ("worker_id",)

    def call(self, worker_id: str, order: dict, localization: dict, files: dict) -> WorkerOutcome:
        worker = self.box.workers.get(worker_id)
        if worker is None:
            return WorkerOutcome(status=WorkerStatus.NOT_CONFIGURED,
                                 message="worker is not registered")
        ctx = WorkerContext(order=WorkOrder.model_validate(order),
                            localization=LocalizationResult.model_validate(localization),
                            files=dict(files))
        out = worker.propose(ctx)
        if not isinstance(out, WorkerOutcome):
            return WorkerOutcome(status=WorkerStatus.FAILED, message="worker returned a bad type")
        p = out.proposal
        if p is not None and (p.worker != worker.identity or p.order_id != ctx.order.order_id):
            return WorkerOutcome(status=WorkerStatus.FAILED,
                                 message="proposal identity does not match the invoked worker/order")
        return out


class _PolicyTool(_Tool):
    name, description = TOOL_POLICY, "Pure diff policy check (scope / budget / dependency)"
    security = ("check",)

    def call(self, check: str, scope: dict, diff: str, claimed_paths: list) -> dict[str, Any]:
        from .swe_contract import PatchScope
        ok, reasons, details = policy_check(check, diff, PatchScope.model_validate(scope),
                                            tuple(claimed_paths))
        return {"ok": ok, "reasons": reasons, "details": details}


class _ApplyTool(_Tool):
    name, description = TOOL_APPLY, "Apply a diff to a throwaway copy of the snapshot"
    paths = ("base_dir",)

    def call(self, base_dir: str, diff: str) -> dict[str, Any]:
        with self.box.scratch(base_dir) as work:
            try:
                touched = apply_diff(work, diff)
            except (PatchError, UnsafePath, OSError) as exc:
                return {"applied": False, "error": str(exc)[:300], "touched": [],
                        "patched_tree_digest": None}
            return {"applied": True, "error": "", "touched": sorted(touched),
                    "patched_tree_digest": tree_digest(work)}


class _TestsTool(_Tool):
    name, description = TOOL_TESTS, "Apply a diff to a fresh copy and run the trusted test argv"
    security = ("argv",)
    paths = ("base_dir",)

    def call(self, base_dir: str, diff: str, argv: list, timeout: float) -> dict[str, Any]:
        with self.box.scratch(base_dir) as work:
            try:
                if diff:                 # empty diff = run on the unpatched base (baseline check)
                    apply_diff(work, diff)
            except (PatchError, UnsafePath, OSError):
                return {"applied": False, "returncode": -1, "timed_out": False, "output": "",
                        "isolation": self.box.runner.isolation}
            res = self.box.runner.run(work, [str(a) for a in argv], float(timeout))
            return {"applied": True, "returncode": res.returncode, "timed_out": res.timed_out,
                    "output": (res.stdout + ("\n" + res.stderr if res.stderr else ""))[-20000:],
                    "isolation": self.box.runner.isolation}


class _StaticTool(_Tool):
    name, description = TOOL_STATIC, "ruff on touched Python files: base copy vs patched copy"
    security = ("select", "ignore")
    paths = ("base_dir",)

    def call(self, base_dir: str, diff: str, select: list, ignore: list,
             timeout: float) -> dict[str, Any]:
        from .swe_scan import diff_findings, ruff_available, run_ruff, validate_rules
        res: dict[str, Any] = {"status": "unavailable", "error": "", "files": [], "base_count": 0,
                               "patched_count": 0, "new_findings": []}
        try:
            sel, ign = validate_rules(select), validate_rules(ignore)
            if not sel:
                raise ValueError("empty rule selection")
            files = sorted(p.path for p in parse_unified_diff(diff)
                           if p.path.endswith((".py", ".pyi")) and not p.is_delete)
        except (ValueError, PatchError) as exc:
            res["error"] = f"bad input: {exc}"[:200]
            return res
        res["files"] = files
        if not files:
            res["status"] = "ok"
            return res
        if not ruff_available():
            res["error"] = "ruff is not installed"
            return res
        with self.box.scratch(base_dir) as work:
            try:
                before = run_ruff(work, files, sel, ign, float(timeout))
                apply_diff(work, diff)
                after = run_ruff(work, files, sel, ign, float(timeout))
            except RuntimeError as exc:
                res["error"] = str(exc)[:200]
                return res
            except (PatchError, UnsafePath, OSError) as exc:
                res["error"] = f"patch did not apply: {exc}"[:200]
                return res
        res.update(status="ok", base_count=len(before), patched_count=len(after),
                   new_findings=diff_findings(before, after))
        return res


class SweToolbox:
    """Operator-side holder of the process-local state the tools need. Agents/workers never get
    this object; they only ever see ``WorkerContext`` data."""

    def __init__(self, workspace_root: str | Path, runner: TestRunner,
                 workers: Mapping[str, CodingWorker] | None = None) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.runner = runner
        self.workers: dict[str, CodingWorker] = dict(workers or {})

    def add_worker(self, worker: CodingWorker) -> None:
        self.workers[worker.identity.worker_id] = worker

    def register(self, gateway: ToolGateway, registered_by: str,
                 tenants: "set[str] | frozenset[str]", allow_actor: str | None = None) -> None:
        """Register the eight tools and allow-list them for ``tenants`` (human principals only;
        the gateway refuses agent principals)."""
        for cls in (_SnapshotTool, _LocalizeTool, _ReadTool, _RepairTool, _PolicyTool,
                    _ApplyTool, _TestsTool, _StaticTool):
            gateway.register_tool(cls(self), registered_by)
        for t in tenants:
            gateway.set_tenant_allowlist(t, set(SWE_TOOL_NAMES), allow_actor or registered_by)

    def inside_workspace(self, p: str | Path) -> Path:
        real = Path(p).resolve()
        try:
            real.relative_to(self.workspace_root)
        except ValueError as exc:
            raise UnsafePath("path is outside the sandbox workspace") from exc
        return real

    def snapshot(self, repo_path: str, run_id: str) -> dict[str, Any]:
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError("invalid run id")
        repo = Path(repo_path).resolve(strict=True)
        if self.workspace_root == repo or repo in self.workspace_root.parents \
                or self.workspace_root in repo.parents:
            raise ValueError("workspace and repository must be disjoint")
        base = self.workspace_root / run_id / "base"
        digest = snapshot_tree(repo, base)
        return {"base_dir": str(base), "digest": digest}

    def scratch(self, base_dir: str):
        return _Scratch(self.inside_workspace(base_dir))

    def cleanup(self, run_id: str) -> None:
        if _RUN_ID.fullmatch(run_id):
            shutil.rmtree(self.workspace_root / run_id, ignore_errors=True)


class _Scratch:
    def __init__(self, base: Path) -> None:
        self._base = base
        self._tmp: Path | None = None

    def __enter__(self) -> Path:
        self._tmp = Path(tempfile.mkdtemp(prefix="scratch-", dir=self._base.parent))
        work = self._tmp / "work"
        snapshot_tree(self._base, work)
        return work

    def __exit__(self, *exc: object) -> None:
        if self._tmp is not None:
            shutil.rmtree(self._tmp, ignore_errors=True)


# ------------------------------------------------------------------ results
PipelineStatus = Literal["allowed", "denied", "worker_unavailable", "stale_base", "refused",
                         "halted"]


_PIPELINE_ALLOWANCE = declassify_allowance(
    "system:swe-pipeline", "SWE pipeline consumes tool results it orchestrates", "swe_pipeline")


@dataclass(frozen=True)
class SweResult:
    status: PipelineStatus
    order: WorkOrder
    run_id: str
    message: str = ""
    worker_outcome: WorkerOutcome | None = None
    proposal: PatchProposal | None = None
    localization: LocalizationResult | None = None
    bundle: EvidenceBundle | None = None
    decision: GateDecision | None = None
    tools_called: tuple[str, ...] = field(default=())

    @property
    def allowed(self) -> bool:
        return self.status == "allowed"


# ------------------------------------------------------------------ the center
class SoftwareEngineeringCenter:
    """``guard`` / ``gateway`` / ``toolbox`` are operator-built (see ``SweToolbox.register`` and
    ``swe_center_manifest``). ``allow_unisolated_tests`` must be set explicitly to accept a
    non-container ``TestRunner`` (fixtures only)."""

    def __init__(self, guard: ExecutionGuard, gateway: ToolGateway, toolbox: SweToolbox, *,
                 signing_key: bytes | None = None, verifier_principal: str = VERIFIER_PRINCIPAL,
                 allow_unisolated_tests: bool = False, gate_timeout_seconds: float = 600.0,
                 limits: ExecutionLimits | None = None, keep_workspaces: bool = False,
                 required_l1: "frozenset[str] | set[str] | None" = None,
                 required_l2: "frozenset[str] | set[str] | None" = None,
                 static_select: tuple[str, ...] = ("E9", "F"),
                 static_ignore: tuple[str, ...] = (), static_timeout: float = 120.0) -> None:
        if is_agent_principal(verifier_principal):
            raise ValueError("verifier principal must not be an agent principal")
        import secrets
        self.guard, self.gateway, self.toolbox = guard, gateway, toolbox
        self._key = signing_key or secrets.token_bytes(32)
        self._vprincipal = verifier_principal
        self._allow_unisolated = allow_unisolated_tests
        self._gate_timeout = gate_timeout_seconds
        self._limits = limits or ExecutionLimits(max_steps=60, max_depth=1, timeout_seconds=900,
                                                 cost_budget=1.0)
        self._keep = keep_workspaces
        # required verifier ids per autonomy level (operator-configurable); every id must exist
        self._required = {AutonomyLevel.L1: frozenset(required_l1 or DEFAULT_REQUIRED_L1),
                          AutonomyLevel.L2: frozenset(required_l2 or DEFAULT_REQUIRED_L2)}
        known = DEFAULT_REQUIRED_L2
        for lvl, ids in self._required.items():
            if not ids <= known or not ids:
                raise ValueError(f"unknown or empty required verifier set for {lvl}")
        self._static = (tuple(static_select), tuple(static_ignore), float(static_timeout))
        self._caller = gateway.caller()

    # operator API ------------------------------------------------------
    def required_for(self, order: WorkOrder) -> frozenset[str]:
        return self._required[order.autonomy_level]

    def make_gate(self, verifiers: list, required: "frozenset[str] | set[str] | None" = None
                  ) -> TrustGate:
        return TrustGate(verifiers, set(required or ALL_VERIFIER_IDS), self._gate_timeout,
                         signing_key=self._key)

    def verify_decision(self, decision: object, max_age_seconds: float | None = 300.0) -> bool:
        return self.make_gate([]).verify_decision(decision, max_age_seconds)

    def run(self, order: WorkOrder, repo_path: str | Path, worker_id: str) -> SweResult:
        """Sync wrapper (not usable inside a running event loop; use ``arun`` there)."""
        return asyncio.run(self.arun(order, repo_path, worker_id))

    async def arun(self, order: WorkOrder, repo_path: str | Path, worker_id: str) -> SweResult:
        run_id = f"run-{uuid4().hex[:16]}"
        called: list[str] = []
        req = AgentRequest(
            agent_id=SWE_AGENT_ID, requested_by=order.requested_by,
            input={"order_id": order.order_id},
            context=AgentExecutionContext(
                tenant_id=order.tenant_id, project_id=order.project_id, task_id=order.task_id,
                trace_id=order.trace_id, sandbox_id=run_id, policy_version=SWE_POLICY_VERSION,
                agent_version=SWE_AGENT_VERSION, model_version="none",
                allowed_tools=list(SWE_TOOL_NAMES), limits=self._limits))
        try:
            session = self.guard.authorize(req)
        except (RegistryError, LookupError, GuardViolation) as exc:
            return SweResult("refused", order, run_id, f"{type(exc).__name__}: {exc}")
        try:
            result = await self._pipeline(session, order, str(repo_path), worker_id, run_id, called)
            session._emit(EventType.COMPLETED, status=result.status)
            return result
        except GuardViolation as exc:
            session._emit(EventType.FAILED, code=exc.code, failure_mode=exc.failure_mode)
            return SweResult("halted", order, run_id, f"{exc.code}: {exc}",
                             tools_called=tuple(called))
        except Exception as exc:
            session._emit(EventType.FAILED, code="runtime_error", error=type(exc).__name__,
                          failure_mode=FailureMode.RUNTIME_ERROR)
            return SweResult("halted", order, run_id, f"runtime_error: {type(exc).__name__}",
                             tools_called=tuple(called))
        finally:
            if not self._keep:
                self.toolbox.cleanup(run_id)

    # internals ---------------------------------------------------------
    def _call(self, session: GuardSession, called: list[str], tool: str, *,
              trusted: Mapping[str, Any] | None = None,
              untrusted_args: Mapping[str, tuple[Any, Provenance]] | None = None,
              sandbox_root: str | None = None) -> Any:
        args: dict[str, Any] = {k: user(v) for k, v in (trusted or {}).items()}
        for k, (v, prov) in (untrusted_args or {}).items():
            args[k] = untrusted(v, prov, k)
        called.append(tool)
        # selected_by / sandbox_root are bound by this (trusted) pipeline when it creates the
        # facade, not passed per call (I3A-1)
        out = self.gateway.caller(selected_by=Provenance.SYSTEM,
                                  sandbox_root=sandbox_root).call(session, tool, args)
        # the pipeline is trusted runtime code that deliberately consumes deterministic tool
        # results (and feeds some onward as trusted args): audited, but not fingerprinted
        return declassify(out, f"swe pipeline consumes {tool} result", _PIPELINE_ALLOWANCE,
                          track=False)

    async def _pipeline(self, session: GuardSession, order: WorkOrder, repo_path: str,
                        worker_id: str, run_id: str, called: list[str]) -> SweResult:
        def call(tool: str, **kw: Any) -> Any:
            return self._call(session, called, tool, **kw)

        # 0. snapshot + stale-base check
        snap = call(TOOL_SNAPSHOT, trusted={"repo_path": repo_path, "run_id": run_id})
        base_dir, snap_digest = snap["base_dir"], snap["digest"]
        if snap_digest != order.base_tree_digest:
            return SweResult("stale_base", order, run_id,
                             "repository does not match the order's base_tree_digest",
                             tools_called=tuple(called))
        # 1. localize (deterministic)
        loc = LocalizationResult.model_validate(call(
            TOOL_LOCALIZE, trusted={"base_dir": base_dir},
            untrusted_args={"failure_output": (order.failure_output, Provenance.EXTERNAL)}))
        files: dict[str, str] = {}
        for rel in (*loc.suspect_files, *loc.test_files)[:MAX_CONTEXT_FILES]:
            try:   # candidate names derive from untrusted text: label TOOL_OUTPUT, path-checked
                files[rel] = call(TOOL_READ, trusted={"base_dir": base_dir},
                                  untrusted_args={"path": (rel, Provenance.TOOL_OUTPUT)},
                                  sandbox_root=base_dir)
            except GuardViolation as exc:
                if getattr(exc, "code", "") in ("kill_switch", "budget_exceeded"):
                    raise
                continue
        # 2. repair (delegated to the untrusted worker)
        outcome: WorkerOutcome
        try:
            outcome = call(TOOL_REPAIR,
                           trusted={"worker_id": worker_id, "order": order.model_dump(mode="json"),
                                    "localization": loc.model_dump(mode="json")},
                           untrusted_args={"files": (files, Provenance.EXTERNAL)})
        except GuardViolation as exc:
            if getattr(exc, "code", "") == "tool_failed":
                return SweResult("worker_unavailable", order, run_id, "worker raised an error",
                                 localization=loc, tools_called=tuple(called))
            raise
        if outcome.status != WorkerStatus.OK or outcome.proposal is None:
            return SweResult("worker_unavailable", order, run_id,
                             f"{outcome.status.value}: {outcome.message}", worker_outcome=outcome,
                             localization=loc, tools_called=tuple(called))
        proposal = outcome.proposal
        # 3. validate: deterministic verifiers -> TrustGate
        vctx = VerificationContext(
            order=order, proposal=proposal, base_dir=base_dir, snapshot_digest=snap_digest,
            call=lambda tool, trusted=None, untrusted=None: self._call(
                session, called, tool, trusted=trusted,
                untrusted_args={k: (v, Provenance.EXTERNAL) for k, v in (untrusted or {}).items()},
                sandbox_root=base_dir),
            runner_isolation=self.toolbox.runner.isolation,
            allow_unisolated=self._allow_unisolated, principal=self._vprincipal,
            static_select=self._static[0], static_ignore=self._static[1],
            static_timeout=self._static[2])
        required = self.required_for(order)
        verifiers = build_verifiers(vctx, required)
        gate = self.make_gate(verifiers, required)
        fam = proposal.worker.model_family
        decision = await gate.evaluate(VerificationRequest(
            subject_digest=proposal.digest(), subject_kind="patch_proposal",
            tenant_id=order.tenant_id, policy_version=SWE_POLICY_VERSION,
            producer_principals=(proposal.worker.principal,),
            producer_model_families=(fam,) if fam else ()))
        items = self._evidence(verifiers, decision.results)
        bundle = EvidenceBundle.build(
            order_id=order.order_id, tenant_id=order.tenant_id,
            base_tree_digest=snap_digest, proposal_digest=proposal.digest(),
            worker=proposal.worker, localization=loc, items=items)
        return SweResult("allowed" if decision.allowed else "denied", order, run_id,
                         "; ".join(decision.reasons)[:500], worker_outcome=outcome,
                         proposal=proposal, localization=loc, bundle=bundle, decision=decision,
                         tools_called=tuple(called))

    @staticmethod
    def _evidence(verifiers: list, results: tuple[VerifierResult, ...]) -> tuple[EvidenceItem, ...]:
        by_id: dict[str, EvidenceItem] = {}
        for v in verifiers:
            for item in v.evidence:
                by_id[item.verifier_id] = item
        for r in results:     # gate refused to run it (independence, timeout): record why
            if r.verifier_id not in by_id:
                by_id[r.verifier_id] = EvidenceItem.build(
                    r.verifier_id, r.verdict, "; ".join(r.reasons) or "no evidence produced")
        return tuple(by_id[k] for k in sorted(by_id))


# ------------------------------------------------------------------ delivery decision
@dataclass(frozen=True)
class DeliveryDecision:
    action: str
    allowed: bool
    reasons: tuple[str, ...]


MERGE_ACTION = "merge_patch"


def evaluate_delivery(center: SoftwareEngineeringCenter, result: SweResult,
                      action: Literal["open_pr", "merge"], *, approval: HumanApproval | None = None,
                      approval_gate: HumanApprovalGate | None = None,
                      now: Any = None) -> DeliveryDecision:
    """Decide (never perform) whether a result may be delivered. L1 orders are sandbox-only.
    ``open_pr`` (L2) needs a fresh, verifiable TrustGate ALLOW bound to the proposal.
    ``merge`` additionally needs a digest-bound HumanApproval from a non-agent that is not the
    producer. Autonomy L3/L4 do not exist for this center."""
    why: list[str] = []
    if result.decision is None or result.proposal is None or result.bundle is None:
        return DeliveryDecision(action, False, ("no verified proposal",))
    d = result.decision
    if not center.verify_decision(d):
        why.append("gate decision is not verifiable (forged, edited or stale)")
    if not d.allowed or d.verdict != Verdict.ALLOW:
        why.append("TrustGate did not ALLOW")
    pd = result.proposal.digest()
    if d.subject_digest != pd or result.bundle.proposal_digest != pd:
        why.append("decision / evidence not bound to this proposal")
    if result.order.autonomy_level != AutonomyLevel.L2:
        why.append("order autonomy L1 is sandbox-only; branch/PR needs L2")
    if action == "merge":
        if approval is None or approval_gate is None:
            why.append("merge requires a human approval and an approval gate")
        else:
            producer = normalize_principal(result.proposal.worker.principal)
            if is_agent_principal(approval.approver) or \
                    normalize_principal(approval.approver) == producer:
                why.append("approver must be a non-agent principal other than the producer")
            kw = {"now": now} if now is not None else {}
            pdec = approval_gate.evaluate(pd, MERGE_ACTION, approval, **kw)
            if not pdec.allowed:
                why.extend(pdec.reasons)
    elif action != "open_pr":
        why.append(f"unknown action: {action}")
    return DeliveryDecision(action, not why, tuple(why))
