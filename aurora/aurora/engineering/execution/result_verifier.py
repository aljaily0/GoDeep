"""Independent result verifier (principal ``service:engineering-result-verifier``).

It trusts nothing from the producer or from ``run_checks``: it re-derives the diff digest, re-applies the patch on a NEW
copy of the base checkout, re-runs the profile build and tests in SEPARATE containers, re-scans the added lines for
secrets, re-checks plan scope/coverage and compares what it observed with what the checks outcome CLAIMED.
Docker unavailable -> ``inconclusive`` (never ``pass``)."""
from __future__ import annotations

import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from uuid import uuid4

from aurora.execution import CommandRunner
from aurora.principals import is_agent_principal, normalize_principal
from aurora.swe_contract import PatchScope, canonical_digest, sha256_text
from aurora.swe_patch import PatchError, SnapshotError, UnsafePath, apply_diff, diff_paths, snapshot_tree, tree_digest
from aurora.swe_scan import scan_added_lines
from aurora.swe_verifiers import policy_check

from .profiles import ExecutionProfile
from .runner import Probe, check_cancel, excerpt, parse_unittest_counts
from .sandbox import CancelCheck, ExecutionCancelled, ProfileSandbox, docker_probe
from .scope import PlanScopeError, plan_coverage, scope_from_plan

RESULT_VERIFIER_PRINCIPAL = "service:engineering-result-verifier"
RESULT_VERIFIER_ID = "aurora.engineering.result_verifier/1"


class VerifierRefused(PermissionError):
    """The verifier refuses to run (agent principal, or not independent of the producer). Stable ``code``."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}"[:300])
        self.code = code


@dataclass(frozen=True)
class ResultVerification:
    verdict: str                      # pass | fail | inconclusive
    verifier: str
    findings: tuple[dict, ...]
    evidence: dict
    verified_at: str

    def to_dict(self) -> dict:
        return {"verdict": self.verdict, "verifier": self.verifier, "findings": [dict(f) for f in self.findings],
                "evidence": dict(self.evidence), "verified_at": self.verified_at}


def _f(code: str, severity: str, message: str, **extra: Any) -> dict:
    return {"code": code, "severity": severity, "message": message[:500], **extra}


def verify_result(*, base_checkout: str | Path, diff: str, claimed_diff_sha256: str, base_tree_digest: str,
                  plan_doc: dict, profile: ExecutionProfile, checks: Mapping[str, Any], execution_id: Any,
                  principal: str = RESULT_VERIFIER_PRINCIPAL, producer_principals: Iterable[str] = (),
                  scope: PatchScope | None = None, probe: Probe | None = None,
                  command_runner: CommandRunner | None = None, docker: str = "docker",
                  cancel_check: CancelCheck | None = None, sandbox_root: str | Path | None = None,
                  now: Callable[[], datetime] | None = None, poll_seconds: float = 0.25) -> ResultVerification:
    """``checks`` is the (JSON) ``ChecksOutcome.to_dict()`` whose claims are cross-checked. ``base_checkout`` must still be
    at the base commit (finalize runs after verification). Raises ``VerifierRefused`` for an agent principal or when the
    principal equals a producer principal; ``ExecutionCancelled`` on cancellation."""
    if is_agent_principal(principal):
        raise VerifierRefused("verifier_is_agent", "an agent principal cannot verify")
    norm = normalize_principal(principal)
    if any(normalize_principal(p) == norm for p in producer_principals):
        raise VerifierRefused("verifier_not_independent", "the verifier principal equals a producer principal")
    base = Path(base_checkout)
    findings: list[dict] = []
    evidence: dict[str, Any] = {"claimed_diff_sha256": claimed_diff_sha256}
    check_cancel(cancel_check)

    # 1. digests
    own = sha256_text(diff)
    evidence["diff_sha256"] = own
    if own != claimed_diff_sha256:
        findings.append(_f("digest_mismatch", "error", "the diff does not match the claimed digest"))
    if checks.get("diff_sha256") not in (None, own):
        findings.append(_f("claim_mismatch", "error", "checks were computed for a different diff"))
    if checks.get("proposal_digest") is None:
        findings.append(_f("claim_missing", "error", "checks do not state the proposal digest"))

    # 2. structure, scope, coverage, secrets (pure)
    paths: tuple[str, ...] = ()
    try:
        paths = diff_paths(diff)
    except PatchError as exc:
        findings.append(_f("diff_invalid", "error", f"diff is not parseable: {exc}"))
    evidence["paths"] = list(paths)
    if paths:
        try:
            scp = scope or scope_from_plan(plan_doc)
        except PlanScopeError as exc:
            scp = None
            findings.append(_f("scope_invalid", "error", str(exc)))
        if scp is not None:
            for check in ("scope", "budget", "dependency"):
                ok, why, _ = policy_check(check, diff, scp, paths)
                if not ok:
                    findings.append(_f(f"{check}_violation", "error", "; ".join(why)))
            findings.extend(plan_coverage(plan_doc, paths))
        secrets = scan_added_lines(diff)
        evidence["secret_findings"] = len(secrets)
        if secrets:
            findings.append(_f("secret_detected", "error", f"{len(secrets)} secret-like added line(s)",
                               rules=sorted({s["rule"] for s in secrets})))

    # 3. fresh copy of the base: re-apply
    check_cancel(cancel_check)
    root = Path(sandbox_root) if sandbox_root else base.parent / "verifier"
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / f"verify-{uuid4().hex[:12]}"
    work = tmp / "work"
    applied = False
    try:
        try:
            base_digest = tree_digest(base)
            evidence["base_tree_digest"] = base_digest
            if base_digest != base_tree_digest:
                findings.append(_f("base_changed", "error", "the base checkout is not at the expected base tree"))
            snapshot_tree(base, work)
            apply_diff(work, diff)
            applied = True
            patched = tree_digest(work)
            evidence["patched_tree_digest"] = patched
            claimed_patched = checks.get("patched_tree_digest")
            if claimed_patched is not None and claimed_patched != patched:
                findings.append(_f("claim_mismatch", "error", "patched tree differs from the one the checks observed"))
        except (PatchError, UnsafePath, SnapshotError, OSError) as exc:
            findings.append(_f("patch_does_not_apply", "error", f"patch does not apply on a fresh base copy: {exc}"))

        # 4. independent sandbox runs (separate containers)
        inconclusive = False
        ran_ok, why = (probe or (lambda img: docker_probe(img, docker=docker, command_runner=command_runner)))(
            profile.image)
        containers: list[str] = []
        if applied and not ran_ok:
            inconclusive = True
            findings.append(_f("sandbox_unavailable", "warning", why))
        elif applied:
            def box(role: str) -> ProfileSandbox:
                return ProfileSandbox(profile, execution_id, role, cancel_check=cancel_check,
                                      command_runner=command_runner, docker=docker, poll_seconds=poll_seconds)
            bb, tb = box("verify-build"), box("verify-test")
            check_cancel(cancel_check)
            b = bb.run(work, profile.build_command, profile.timeout_seconds)
            check_cancel(cancel_check)
            t = tb.run(work, profile.test_command, profile.timeout_seconds)
            if bb.cancelled or tb.cancelled:
                raise ExecutionCancelled("cancelled")
            containers = [*bb.containers, *tb.containers]
            out = tb.records[-1].output
            counts = parse_unittest_counts(out)
            evidence.update(build_returncode=b.returncode, tests_returncode=t.returncode, tests_timed_out=t.timed_out,
                            tests_counts=counts,
                            tests_output_sha256=sha256_text(excerpt(out, profile.output_limit_chars)))
            infra = lambda r: r.returncode in (125, 126, 127) and not r.timed_out        # noqa: E731
            if infra(b) or infra(t):
                inconclusive = True
                findings.append(_f("sandbox_error", "warning", "the sandbox could not run the commands"))
            else:
                if b.returncode != 0 or b.timed_out:
                    findings.append(_f("build_failed", "error", f"build failed (rc={b.returncode})"))
                if t.returncode != 0 or t.timed_out:
                    findings.append(_f("tests_failed", "error",
                                       f"tests failed (rc={t.returncode}, timed_out={t.timed_out})"))
                # claims vs observations
                ct, cb = checks.get("tests") or {}, checks.get("build") or {}
                obs_t = "passed" if t.returncode == 0 and not t.timed_out else "failed"
                obs_b = "passed" if b.returncode == 0 and not b.timed_out else "failed"
                if ct.get("status") != obs_t:
                    findings.append(_f("claim_mismatch", "error",
                                       f"checks claim tests {ct.get('status')!r}, observed {obs_t!r}"))
                if cb.get("status") != obs_b:
                    findings.append(_f("claim_mismatch", "error",
                                       f"checks claim build {cb.get('status')!r}, observed {obs_b!r}"))
                claimed_counts = (ct.get("details") or {}).get("counts") or {}
                if claimed_counts.get("ran") is not None and counts.get("ran") != claimed_counts.get("ran"):
                    findings.append(_f("claim_mismatch", "error", "number of tests run differs from the checks claim"))
        evidence["containers"] = containers
        prior = set(checks.get("containers") or ())
        if prior & set(containers):
            findings.append(_f("not_independent", "error", "verification reused a producer container"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    gate = checks.get("gate") or {}
    if gate.get("allowed") is not True:
        findings.append(_f("checks_not_allowed", "error", "the checks gate did not allow this patch"))
    evidence["checks_digest"] = canonical_digest({k: checks.get(k) for k in ("diff_sha256", "proposal_digest",
                                                                             "patched_tree_digest", "evidence")})
    errors = [x for x in findings if x["severity"] == "error"]
    verdict = "fail" if errors else ("inconclusive" if inconclusive or not applied else "pass")
    stamp = (now() if now else datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    return ResultVerification(verdict, RESULT_VERIFIER_ID, tuple(findings), evidence, stamp)
