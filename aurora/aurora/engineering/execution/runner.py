"""Build + test + scan the proposed patch inside the Docker sandbox, gated by the Software Engineering Center.

``run_checks`` wraps ``SoftwareEngineeringCenter`` (apply on a fresh copy, scope/budget/dependency policy, tests in the
sandbox, secret scan, SBOM evidence, static analysis where ruff exists; ``baseline_fails`` does not apply to feature
work) plus a ``compileall`` build run in the sandbox. Docker missing -> status ``unavailable`` and the gate FAILS CLOSED.
The center is built in-process with bootstrap service principals (the kernel needs a registered, approved and active
manifest; the backend supplies the real requester and tenant)."""
from __future__ import annotations

import asyncio
import concurrent.futures
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping
from uuid import uuid4

from aurora.agent_contract import AutonomyLevel, ExecutionLimits
from aurora.execution import CommandRunner
from aurora.execution_guard import ExecutionGuard, ListEventSink, StaticRequesterPolicy
from aurora.platform_registry import ManifestRegistry
from aurora.swe_contract import PatchProposal, PatchScope, WorkOrder, WorkerOutcome, WorkerStatus, sha256_text
from aurora.swe_patch import PatchError, SnapshotError, UnsafePath, apply_diff, diff_paths, snapshot_tree
from aurora.swe_pipeline import SoftwareEngineeringCenter, SweResult, SweToolbox, swe_center_manifest
from aurora.swe_scan import redact_output, ruff_available
from aurora.swe_verifiers import (DEFAULT_REQUIRED_L2, V_BASELINE, V_DEPS, V_SBOM, V_SECRETS, V_STATIC, V_TESTS,
                                  V_APPLIES)
from aurora.tool_gateway import ToolGateway

from .profiles import ExecutionProfile, profile_json
from .sandbox import (CancelCheck, ExecutionCancelled, ProfileSandbox, UnavailableSandbox, docker_probe)
from .scope import plan_coverage, scope_from_plan
from .workspace import PreparedWorkspace

DEFAULT_REQUESTER = "service:engineering-executor"
_BOOT_REGISTRANT = "service:engineering-bootstrap"
_BOOT_VALIDATOR = "service:engineering-bootstrap-validator"
_BOOT_APPROVER = "service:engineering-bootstrap-approver"
REQUIRED_FEATURE_VERIFIERS = frozenset(DEFAULT_REQUIRED_L2 - {V_BASELINE})
_RAN = re.compile(r"^Ran (\d+) tests? in ", re.M)
_FAILED = re.compile(r"^FAILED \((.*)\)\s*$", re.M)
_OK = re.compile(r"^OK(?: \((.*)\))?\s*$", re.M)
_KV = re.compile(r"(failures|errors|skipped|expected failures|unexpected successes)=(\d+)")
Probe = Callable[[str], "tuple[bool, str]"]


@dataclass(frozen=True)
class CheckResult:
    status: str                      # passed | failed | skipped | unavailable | error
    summary: str = ""
    output_excerpt: str = ""
    findings: tuple[dict, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"status": self.status, "summary": self.summary[:1000], "output_excerpt": self.output_excerpt,
                "findings": [dict(f) for f in self.findings], "details": dict(self.details)}


@dataclass(frozen=True)
class ChecksOutcome:
    status: str                      # completed | unavailable
    profile: dict
    build: CheckResult
    tests: CheckResult
    static_analysis: CheckResult
    secret_scan: CheckResult
    dependency_scan: CheckResult
    plan_coverage: CheckResult
    gate: dict
    tools_called: tuple[str, ...]
    diff_sha256: str
    proposal_digest: str
    patched_tree_digest: str | None
    containers: tuple[str, ...]
    evidence: dict

    @property
    def allowed(self) -> bool:
        return bool(self.gate.get("allowed"))

    def to_dict(self) -> dict:
        return {"status": self.status, "profile": self.profile, "build": self.build.to_dict(),
                "tests": self.tests.to_dict(), "static_analysis": self.static_analysis.to_dict(),
                "secret_scan": self.secret_scan.to_dict(), "dependency_scan": self.dependency_scan.to_dict(),
                "plan_coverage": self.plan_coverage.to_dict(), "gate": dict(self.gate),
                "tools_called": list(self.tools_called), "diff_sha256": self.diff_sha256,
                "proposal_digest": self.proposal_digest, "patched_tree_digest": self.patched_tree_digest,
                "containers": list(self.containers), "evidence": dict(self.evidence)}


# --------------------------------------------------------------------------------------------- helpers
def parse_unittest_counts(output: str) -> dict:
    """Counts from unittest's summary lines (``Ran N tests`` + ``OK`` / ``FAILED (failures=1, errors=2)``)."""
    counts: dict[str, int] = {}
    m = _RAN.search(output)
    if not m:
        return counts
    counts["ran"] = int(m.group(1))
    tail = output[m.end():]
    f = _FAILED.search(tail)
    ok = _OK.search(tail)
    extra = f.group(1) if f else (ok.group(1) if ok and ok.group(1) else "")
    for k, v in _KV.findall(extra or ""):
        counts[k.replace(" ", "_")] = int(v)
    counts["outcome_ok"] = 1 if (ok and not f) else 0
    return counts


def excerpt(output: str, limit: int) -> str:
    """Redacted (secret-like lines), tail-truncated log excerpt safe to store."""
    red = redact_output(output or "")
    return red[-limit:] if len(red) > limit else red


def check_cancel(cancel: CancelCheck | None) -> None:
    if cancel is not None and cancel():
        raise ExecutionCancelled("cancelled")


class _Replay:
    def __init__(self, proposal: PatchProposal) -> None:
        self.identity, self._p = proposal.worker, proposal

    def propose(self, context) -> WorkerOutcome:
        return WorkerOutcome(status=WorkerStatus.OK, proposal=self._p)


def build_center(sandbox_root: Path, runner, *, tenant_id: str, requested_by: str,
                 required: frozenset[str], limits: ExecutionLimits | None = None) -> SoftwareEngineeringCenter:
    sink = ListEventSink()
    registry = ManifestRegistry()
    m = swe_center_manifest()
    registry.register(m, _BOOT_REGISTRANT)
    registry.validate(m.id, m.version, _BOOT_VALIDATOR)
    registry.approve(m.id, m.version, _BOOT_APPROVER)
    registry.activate(m.id, m.version, _BOOT_APPROVER)
    guard = ExecutionGuard(registry, sink, requester_policy=StaticRequesterPolicy({requested_by: {tenant_id}}),
                           require_requester_policy=True)
    gateway = ToolGateway(sink)
    box = SweToolbox(sandbox_root, runner)
    box.register(gateway, _BOOT_REGISTRANT, {tenant_id})
    return SoftwareEngineeringCenter(guard, gateway, box, required_l2=required, limits=limits)


def _run_center(center: SoftwareEngineeringCenter, order: WorkOrder, repo: Path, worker_id: str) -> SweResult:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return center.run(order, repo, worker_id)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:      # called from inside an event loop
        return ex.submit(center.run, order, repo, worker_id).result()


def _item(res: SweResult | None, vid: str):
    if res is None or res.bundle is None:
        return None
    return next((i for i in res.bundle.items if i.verifier_id == vid), None)


def _from_item(item, *, name: str, ok_status: str = "passed") -> CheckResult:
    if item is None:
        return CheckResult("skipped", f"{name}: no evidence (check did not run)")
    v = item.verdict.value
    status = ok_status if v == "allow" else ("unavailable" if v == "inconclusive" else "failed")
    return CheckResult(status, item.summary, details={"digest": item.digest})


# --------------------------------------------------------------------------------------------- public API
def run_checks(*, workspace: PreparedWorkspace, proposal: PatchProposal, plan_doc: dict, profile: ExecutionProfile,
               tenant_id: str, task_id: Any, execution_id: Any, trace_id: str = "",
               requested_by: str = DEFAULT_REQUESTER, scope: PatchScope | None = None,
               probe: Probe | None = None, command_runner: CommandRunner | None = None, docker: str = "docker",
               cancel_check: CancelCheck | None = None, sandbox_root: Path | None = None,
               static_analysis: bool | None = None, poll_seconds: float = 0.25) -> ChecksOutcome:
    """Run build, tests and scans for ``proposal`` against the pristine checkout of ``workspace``. Raises
    ``ExecutionCancelled`` when ``cancel_check`` fires (before each step and while a container runs; the container is
    killed). ``PlanScopeError`` propagates when the plan yields no scope. Never raises for a failing check: the result's
    ``gate`` carries the decision."""
    scope = scope or scope_from_plan(plan_doc)
    check_cancel(cancel_check)
    ok_docker, why = (probe or (lambda img: docker_probe(img, docker=docker, command_runner=command_runner)))(
        profile.image)
    sandbox_root = Path(sandbox_root or (workspace.run_dir / "sandbox"))
    sandbox_root.mkdir(parents=True, exist_ok=True)
    mk = (lambda role: ProfileSandbox(profile, execution_id, role, cancel_check=cancel_check,
                                      command_runner=command_runner, docker=docker, poll_seconds=poll_seconds)
          ) if ok_docker else (lambda role: UnavailableSandbox(why))
    build_box, test_box = mk("build"), mk("test")
    reasons: list[str] = []
    diff = proposal.diff
    claimed = proposal.base_tree_digest
    if claimed != workspace.base_tree_digest:
        reasons.append("proposal base digest differs from the workspace base")

    # 1. build (compileall) on a fresh patched copy
    check_cancel(cancel_check)
    build = CheckResult("skipped", "build not run")
    tmp = sandbox_root / f"build-{uuid4().hex[:12]}"
    try:
        work = tmp / "work"
        try:
            snapshot_tree(workspace.checkout, work)
            apply_diff(work, diff)
        except (PatchError, UnsafePath, SnapshotError, OSError) as exc:
            build = CheckResult("error", f"patch could not be applied for the build: {str(exc)[:200]}")
        else:
            if not ok_docker:
                build = CheckResult("unavailable", why)
            else:
                r = build_box.run(work, profile.build_command, profile.timeout_seconds)
                rec = build_box.records[-1]
                st = "passed" if r.returncode == 0 and not r.timed_out else (
                    "error" if r.returncode in (125, 126, 127) and not r.timed_out else "failed")
                build = CheckResult(st, "build passed" if st == "passed" else
                                    f"build {st} (rc={r.returncode}, timed_out={r.timed_out})",
                                    excerpt(rec.output, profile.output_limit_chars),
                                    details={"returncode": r.returncode, "timed_out": r.timed_out,
                                             "command": list(profile.build_command), "container": rec.container,
                                             "output_truncated": rec.truncated, "limit_exceeded": rec.limit_exceeded})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    check_cancel(cancel_check)
    if build_box.cancelled:
        raise ExecutionCancelled("cancelled")

    # 2. center: apply / scope / budget / dependency / tests / secrets / sbom / static
    required = set(REQUIRED_FEATURE_VERIFIERS)
    ruff = ruff_available() if static_analysis is None else static_analysis
    if not ruff:
        required.discard(V_STATIC)
    center = build_center(sandbox_root, test_box, tenant_id=str(tenant_id), requested_by=requested_by,
                          required=frozenset(required))
    order = WorkOrder(order_id=proposal.order_id, tenant_id=str(tenant_id), project_id="repository",
                      task_id=str(task_id), trace_id=trace_id or "trace", requested_by=requested_by,
                      objective=str(plan_doc.get("objective", ""))[:4000], base_tree_digest=proposal.base_tree_digest,
                      test_command=profile.test_command, test_timeout_seconds=float(profile.timeout_seconds),
                      scope=scope, autonomy_level=AutonomyLevel.L2)
    center.toolbox.add_worker(_Replay(proposal))
    result = _run_center(center, order, workspace.checkout, proposal.worker.worker_id)
    check_cancel(cancel_check)
    if test_box.cancelled:
        raise ExecutionCancelled("cancelled")

    # 3. map evidence
    t_item = _item(result, V_TESTS)
    rec = next((r for r in reversed(getattr(test_box, "records", [])) if r.argv == tuple(profile.test_command)), None)
    if not ok_docker:
        tests = CheckResult("unavailable", why)
    elif rec is None:
        tests = _from_item(t_item, name="tests")
        if tests.status == "passed":
            tests = CheckResult("error", "tests evidence without a sandbox run")
    else:
        counts = parse_unittest_counts(rec.output)
        st = "passed" if rec.returncode == 0 and not rec.timed_out else (
            "error" if rec.returncode in (125, 126, 127) and not rec.timed_out else "failed")
        tests = CheckResult(
            st, "tests passed" if st == "passed" else f"tests {st} (rc={rec.returncode}, timed_out={rec.timed_out})",
            excerpt(rec.output, profile.output_limit_chars),
            details={"returncode": rec.returncode, "timed_out": rec.timed_out, "counts": counts,
                     "command": list(profile.test_command), "container": rec.container,
                     "output_sha256": sha256_text(excerpt(rec.output, profile.output_limit_chars)),
                     "seconds": rec.seconds, "output_truncated": rec.truncated,
                     "limit_exceeded": rec.limit_exceeded})
    s_item = _item(result, V_STATIC)
    static = _from_item(s_item, name="static analysis") if ruff else CheckResult(
        "unavailable", "ruff is not installed: static analysis was not required")
    sec_item = _item(result, V_SECRETS)
    secrets = _from_item(sec_item, name="secret scan")
    if sec_item is not None:
        secrets = CheckResult(secrets.status, secrets.summary, findings=tuple(sec_item.details.get("findings", [])),
                              details=secrets.details)
    d_item, sbom = _item(result, V_DEPS), _item(result, V_SBOM)
    deps = _from_item(d_item, name="dependency check")
    if d_item is not None:
        deps = CheckResult(deps.status, deps.summary, details={
            "dependency_files": d_item.details.get("dependency_files", []),
            "sbom": (sbom.details.get("sbom") if sbom is not None else None), "digest": d_item.digest})
    a_item = _item(result, V_APPLIES)
    patched = a_item.details.get("patched_tree_digest") if a_item is not None else None

    try:
        paths = diff_paths(diff)
        cov = plan_coverage(plan_doc, paths)
    except PatchError:
        cov = [{"code": "diff_invalid", "severity": "error", "path": "", "message": "diff is not parseable"}]
    cov_err = [f for f in cov if f["severity"] == "error"]
    coverage = CheckResult("failed" if cov_err else "passed",
                           f"{len(cov_err)} out-of-plan change(s)" if cov_err else "all changes are within the plan",
                           findings=tuple(cov))

    # 4. gate: fail closed
    if result.decision is None:
        reasons.append(f"center {result.status}: {result.message}"[:300])
    elif not result.allowed:
        reasons.extend(result.decision.reasons)
    if build.status != "passed":
        reasons.append(f"build {build.status}")
    if cov_err:
        reasons.append("patch changes paths outside the approved plan")
    if not ok_docker:
        reasons.append(why)
    allowed = result.allowed and build.status == "passed" and not cov_err and ok_docker and not reasons
    d = result.decision
    gate = {"allowed": allowed, "verdict": "allow" if allowed else "deny",
            "reasons": [] if allowed else [str(r)[:300] for r in dict.fromkeys(reasons)] or ["denied"],
            "subject_digest": proposal.digest(), "decision_id": d.decision_id if d else None,
            "required": sorted(required)}
    evidence = {i.verifier_id: i.digest for i in (result.bundle.items if result.bundle else ())}
    return ChecksOutcome(
        status="completed" if ok_docker else "unavailable", profile=profile_json(profile), build=build, tests=tests,
        static_analysis=static, secret_scan=secrets, dependency_scan=deps, plan_coverage=coverage, gate=gate,
        tools_called=tuple(result.tools_called), diff_sha256=proposal.diff_sha256, proposal_digest=proposal.digest(),
        patched_tree_digest=patched, containers=tuple(build_box.containers) + tuple(test_box.containers),
        evidence=evidence)
