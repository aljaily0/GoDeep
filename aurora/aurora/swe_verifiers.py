"""Deterministic verifiers for patch proposals + sandbox test runners (ADR-0009).

Verifiers implement ``trust.Verifier`` (DETERMINISTIC, declared lineage = the verification
service, never a model family) and are bound to ONE proposal: a request whose subject digest does
not equal the bound proposal's digest is denied. Every verifier records an ``EvidenceItem`` (with
a digest) in ``self.evidence``. Side-effecting work (apply on a copy, run tests) is done through
``ctx.call(tool, ...)`` = the governed ToolGateway; pure policy checks go through the
``swe_policy_check`` tool as well, so a kill switch / budget stops the whole pipeline.
"""
from __future__ import annotations

import fnmatch
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

from .execution import DockerSandboxRunner, SandboxResult
from .swe_contract import EvidenceItem, PatchProposal, WorkOrder, PatchScope, sha256_text
from .swe_localize import is_test_path
from .swe_patch import PatchError, diff_paths, parse_unified_diff
from .trust import VerificationRequest, VerifierKind, VerifierLineage, VerifierResult, Verdict

VERIFIER_PRINCIPAL = "service:swe-verifier"
V_APPLIES = "swe.patch_applies"
V_SCOPE = "swe.scope"
V_BUDGET = "swe.diff_budget"
V_DEPS = "swe.dependency_files"
V_TESTS = "swe.tests_pass"
ALL_VERIFIER_IDS = frozenset({V_APPLIES, V_SCOPE, V_BUDGET, V_DEPS, V_TESTS})

# ------------------------------------------------------------------ path classes
_PROTECTED_SEGMENTS = frozenset({".git", ".github", ".gitlab", ".circleci", ".husky", ".azure",
                                 "policies", "policy", "secrets", ".aurora"})
_PROTECTED_NAMES = ("*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*", ".env",
                    ".env.*", "*.env", ".npmrc", ".pypirc", ".netrc", "credentials*", "secrets.*",
                    ".gitlab-ci.yml", "azure-pipelines.yml", "jenkinsfile*", "codeowners",
                    ".pre-commit-config.yaml", "dockerfile*", "docker-compose*", ".gitattributes",
                    ".gitmodules", "cloudbuild.y*ml", "bitbucket-pipelines.yml", ".travis.yml",
                    "appveyor.yml")
_DEPENDENCY_NAMES = ("requirements*.txt", "requirements*.in", "constraints*.txt", "pyproject.toml",
                     "setup.py", "setup.cfg", "pipfile", "pipfile.lock", "poetry.lock", "uv.lock",
                     "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
                     "go.mod", "go.sum", "cargo.toml", "cargo.lock", "pom.xml", "build.gradle",
                     "build.gradle.kts", "gemfile", "gemfile.lock", "composer.json",
                     "composer.lock", "environment.yml", "conda-lock.yml", "tox.ini")


def is_protected_path(rel: str) -> bool:
    low = rel.casefold()
    segs = low.split("/")
    if any(s in _PROTECTED_SEGMENTS for s in segs[:-1]):
        return True
    return any(fnmatch.fnmatchcase(segs[-1], pat) for pat in _PROTECTED_NAMES) \
        or segs[-1] in _PROTECTED_SEGMENTS


def is_dependency_path(rel: str) -> bool:
    name = rel.casefold().split("/")[-1]
    return any(fnmatch.fnmatchcase(name, pat) for pat in _DEPENDENCY_NAMES)


# ------------------------------------------------------------------ pure policy checks
def policy_check(check: str, diff: str, scope: PatchScope,
                 claimed_paths: Sequence[str] = ()) -> tuple[bool, list[str], dict[str, Any]]:
    """Return (ok, reasons, details). ``check`` in {scope, budget, dependency}."""
    try:
        patches = parse_unified_diff(diff)
    except PatchError as exc:
        return False, [f"diff not parseable: {exc}"], {}
    paths = sorted(p.path for p in patches)
    reasons: list[str] = []
    details: dict[str, Any] = {"paths": paths}
    if check == "scope":
        if sorted(claimed_paths) != paths:
            reasons.append("worker's declared touched_paths differ from the paths in the diff")
        for p in paths:
            if is_protected_path(p):
                reasons.append(f"protected path (CI/secret/policy/VCS): {p}")
            elif is_test_path(p) and not scope.allow_test_changes:
                reasons.append(f"test file change not allowed: {p}")
            if not any(fnmatch.fnmatchcase(p, g) for g in scope.allowed_paths):
                reasons.append(f"path outside allowed scope: {p}")
    elif check == "budget":
        files = len(patches)
        lines = sum(f.added + f.removed for f in patches)
        size = len(diff.encode("utf-8"))
        details.update(files=files, changed_lines=lines, diff_bytes=size,
                       limits={"files": scope.max_files, "lines": scope.max_changed_lines,
                               "bytes": scope.max_diff_bytes})
        if files > scope.max_files:
            reasons.append(f"too many files: {files} > {scope.max_files}")
        if lines > scope.max_changed_lines:
            reasons.append(f"too many changed lines: {lines} > {scope.max_changed_lines}")
        if size > scope.max_diff_bytes:
            reasons.append(f"diff too large: {size} > {scope.max_diff_bytes} bytes")
    elif check == "dependency":
        deps = [p for p in paths if is_dependency_path(p)]
        details["dependency_files"] = deps
        if deps and not scope.allow_dependency_changes:
            reasons.append(f"dependency file change not allowed: {', '.join(deps)}")
    else:
        return False, [f"unknown check: {check}"], {}
    return not reasons, reasons, details


# ------------------------------------------------------------------ sandbox runners
class TestRunner(Protocol):
    """Runs argv inside ``workdir``. ``isolation`` is "container" or "none"."""
    __test__ = False
    isolation: str

    def run(self, workdir: Path, argv: Sequence[str], timeout_seconds: float) -> SandboxResult: ...


class DockerTestRunner:
    """Wraps execution.DockerSandboxRunner (pinned image, no network, read-only root, no caps).
    The work copy is bind-mounted read-write; the copy is throwaway."""
    __test__ = False
    isolation = "container"

    def __init__(self, image: str, **limits: Any) -> None:
        self._image, self._limits = image, limits

    def run(self, workdir: Path, argv: Sequence[str], timeout_seconds: float) -> SandboxResult:
        return DockerSandboxRunner(workdir, image=self._image, timeout_seconds=timeout_seconds,
                                   **self._limits).execute(argv)


class SubprocessTestRunner:
    """NOT a sandbox. Runs argv as a plain child process in the throwaway copy with a scrubbed
    environment and a timeout. Only for hermetic fixtures / CI of AURORA itself: the verifier
    refuses it unless ``allow_unisolated=True`` is passed explicitly."""
    __test__ = False
    isolation = "none"

    def run(self, workdir: Path, argv: Sequence[str], timeout_seconds: float) -> SandboxResult:
        argv = list(argv)
        if argv and argv[0] in ("python", "python3"):
            argv[0] = sys.executable
        env = {k: v for k, v in os.environ.items()
               if k in ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "COMSPEC", "PATHEXT")}
        env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONHASHSEED="0", PYTHONUTF8="1")
        try:
            done = subprocess.run(argv, cwd=workdir, env=env, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout_seconds,
                                  check=False, shell=False)
            return SandboxResult(done.returncode, (done.stdout or "")[-20000:],
                                 (done.stderr or "")[-20000:])
        except subprocess.TimeoutExpired as exc:
            return SandboxResult(124, str(exc.stdout or "")[-20000:], "timed out", True)
        except OSError as exc:
            return SandboxResult(127, "", f"cannot run: {type(exc).__name__}")


# ------------------------------------------------------------------ verifiers
GovernedCall = Callable[..., Any]


@dataclass
class VerificationContext:
    """Per-proposal binding. ``call(tool, trusted=..., untrusted=...)`` is the governed
    ToolGateway call (returns the unwrapped tool result)."""
    order: WorkOrder
    proposal: PatchProposal
    call: GovernedCall
    base_dir: str
    snapshot_digest: str
    runner_isolation: str
    allow_unisolated: bool = False
    principal: str = VERIFIER_PRINCIPAL


class _SweVerifier:
    kind = VerifierKind.DETERMINISTIC
    requires_independence = False
    verifier_id = ""

    def __init__(self, ctx: VerificationContext) -> None:
        self.ctx = ctx
        self.lineage = VerifierLineage(model_family=None, principal=ctx.principal)
        self.evidence: list[EvidenceItem] = []

    def _check(self) -> tuple[Verdict, str, dict[str, Any], str]:
        raise NotImplementedError

    async def verify(self, request: VerificationRequest) -> VerifierResult:
        vid = self.verifier_id
        if request.subject_digest != self.ctx.proposal.digest():
            verdict, summary, details, prov = (Verdict.DENY, "subject digest is not the bound "
                                               "proposal", {}, "deterministic")
        else:
            try:
                verdict, summary, details, prov = self._check()
            except Exception as exc:       # governed-call refusals, crashes: fail closed
                verdict, summary, details, prov = (
                    Verdict.DENY, f"verifier error: {type(exc).__name__}: {str(exc)[:200]}",
                    {}, "deterministic")
        item = EvidenceItem.build(vid, verdict, summary, details, prov)  # type: ignore[arg-type]
        self.evidence.append(item)
        return VerifierResult(verifier_id=vid, verdict=verdict,
                              reasons=() if verdict == Verdict.ALLOW else (summary,))

    def _policy(self, check: str) -> tuple[Verdict, str, dict[str, Any], str]:
        r = self.ctx.call("swe_policy_check", trusted={"check": check, "scope":
                          self.ctx.order.scope.model_dump(mode="json")},
                          untrusted={"diff": self.ctx.proposal.diff,
                                     "claimed_paths": list(self.ctx.proposal.touched_paths)})
        ok = bool(r["ok"])
        return (Verdict.ALLOW if ok else Verdict.DENY,
                "ok" if ok else "; ".join(r["reasons"])[:900], r["details"], "deterministic")


class PatchAppliesVerifier(_SweVerifier):
    """Base digests agree (proposal == order == snapshot) and the diff applies cleanly, with zero
    fuzz, to a throwaway copy of the snapshot."""
    verifier_id = V_APPLIES

    def _check(self):
        c = self.ctx
        if not (c.proposal.base_tree_digest == c.order.base_tree_digest == c.snapshot_digest):
            return (Verdict.DENY, "base digest mismatch between proposal, order and snapshot",
                    {"proposal": c.proposal.base_tree_digest, "order": c.order.base_tree_digest,
                     "snapshot": c.snapshot_digest}, "deterministic")
        r = c.call("swe_apply_patch", trusted={"base_dir": c.base_dir},
                   untrusted={"diff": c.proposal.diff})
        if not r["applied"]:
            return Verdict.DENY, f"patch does not apply: {r['error']}"[:900], {}, "deterministic"
        return (Verdict.ALLOW, "patch applies cleanly to the stated base",
                {"touched": r["touched"], "patched_tree_digest": r["patched_tree_digest"]},
                "deterministic")


class ScopeVerifier(_SweVerifier):
    verifier_id = V_SCOPE

    def _check(self):
        return self._policy("scope")


class DiffBudgetVerifier(_SweVerifier):
    verifier_id = V_BUDGET

    def _check(self):
        return self._policy("budget")


class DependencyFilesVerifier(_SweVerifier):
    verifier_id = V_DEPS

    def _check(self):
        return self._policy("dependency")


class RequiredTestsVerifier(_SweVerifier):
    """Runs the order's (trusted) test command on a fresh patched copy inside the sandbox."""
    verifier_id = V_TESTS

    def _check(self):
        c = self.ctx
        if c.runner_isolation != "container" and not c.allow_unisolated:
            return (Verdict.DENY, "tests were not run: no isolated sandbox is configured",
                    {"isolation": c.runner_isolation}, "deterministic")
        r = c.call("swe_run_tests",
                   trusted={"base_dir": c.base_dir, "argv": list(c.order.test_command),
                            "timeout": c.order.test_timeout_seconds},
                   untrusted={"diff": c.proposal.diff})
        details = {"argv": list(c.order.test_command), "isolation": r["isolation"],
                   "returncode": r["returncode"], "timed_out": r["timed_out"],
                   "output_sha256": sha256_text(r["output"]), "output_tail": r["output"][-1500:],
                   "applied": r["applied"]}
        if not r["applied"]:
            return Verdict.DENY, "patch did not apply; tests not run", details, "deterministic"
        ok = r["returncode"] == 0 and not r["timed_out"]
        return (Verdict.ALLOW if ok else Verdict.DENY,
                "required tests passed" if ok else
                f"required tests failed (rc={r['returncode']}, timed_out={r['timed_out']})",
                details, "tool_output")


def build_verifiers(ctx: VerificationContext) -> list[_SweVerifier]:
    return [PatchAppliesVerifier(ctx), ScopeVerifier(ctx), DiffBudgetVerifier(ctx),
            DependencyFilesVerifier(ctx), RequiredTestsVerifier(ctx)]
