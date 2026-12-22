"""Independent verifier (principal ``service:engineering-plan-verifier``). It never trusts the agent: cited evidence is
re-read from the repository (same sanitization) and compared by digest; the plan is re-validated; approval binding and
trace completeness of an execution request are re-derived from the supplied records."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Mapping, Sequence

from .inspection import recompute_evidence
from .plan_validation import (EXECUTION_CAPABILITIES, FORBIDDEN_CAPABILITIES, PHASE3_ALLOWED_CAPABILITIES,
                              plan_digest, validate_plan)
from .repository import RepositoryError, RepositoryProvider

VERIFIER_ID = "aurora.engineering.plan_verifier/1"
VERIFIER_PRINCIPAL = "service:engineering-plan-verifier"


@dataclass(frozen=True)
class VerificationOutcome:
    verdict: Literal["pass", "fail", "error"]
    findings: tuple[dict, ...]
    evidence: dict
    subject_digest: str
    verifier: str = VERIFIER_ID


def _cited(plan: Mapping) -> set[str]:
    ids = {e for f in plan.get("findings", []) for e in f.get("evidence_ids", [])}
    ids |= {e for c in plan.get("affected_components", []) for e in c.get("evidence_ids", [])}
    ids |= {e for c in plan.get("claims", []) for e in c.get("evidence_ids", [])}
    return ids


def verify_plan(plan_doc: dict, *, provider: RepositoryProvider, evidence: Mapping[str, dict],
                excerpts_digest: Mapping[str, str], expected_revision: str | None,
                tenant_id: str | None = None, task_id: int | None = None, plan_tenant_id: str | None = None,
                plan_task_id: int | None = None, max_chars: int = 12_000) -> VerificationOutcome:
    """Optional tenant/task kwargs enable the tenant/task match checks (skipped, and said so, when omitted)."""
    findings: list[dict] = []
    digest = plan_digest(plan_doc) if isinstance(plan_doc, dict) else ""
    ev_out: dict[str, Any] = {"checked": [], "mismatched": [], "tenant_task_checked": tenant_id is not None}
    try:
        cur = provider.revision().label
        if expected_revision is not None and cur != expected_revision:
            findings.append({"code": "revision_changed", "severity": "error",
                             "message": "repository revision differs from the inspected revision"})
        ev_out["revision"] = {"expected": expected_revision, "current": cur}
        cited = _cited(plan_doc)
        for eid in sorted(cited):
            ev = evidence.get(eid)
            if ev is None:
                findings.append({"code": "evidence_unknown", "severity": "error", "evidence_id": eid,
                                 "message": "cited evidence id is not in the recorded context"})
                continue
            recorded = excerpts_digest.get(eid) or ev.get("sha256")
            if ev.get("sha256") and excerpts_digest.get(eid) and ev["sha256"] != excerpts_digest[eid]:
                recorded = None
            try:
                now = recompute_evidence(provider, ev, max_chars=max_chars)
            except RepositoryError as exc:
                now = None
                findings.append({"code": "evidence_unreadable", "severity": "error", "evidence_id": eid,
                                 "message": f"cited evidence cannot be re-read ({exc.code})"})
            ev_out["checked"].append(eid)
            if now is not None and now != recorded:
                ev_out["mismatched"].append(eid)
                findings.append({"code": "evidence_mismatch", "severity": "error", "evidence_id": eid,
                                 "message": "recomputed excerpt digest differs from the recorded digest"})
        known = set(evidence)
        for c in plan_doc.get("claims", []):
            if c.get("type") == "verified_repository_fact" and (not c.get("evidence_ids")
                                                                or any(i not in known for i in c["evidence_ids"])):
                findings.append({"code": "claim_unsupported", "severity": "error",
                                 "message": "verified fact claim without known evidence"})
        for f in plan_doc.get("findings", []):
            if f.get("kind") == "fact" and (not f.get("evidence_ids") or any(i not in known for i in f["evidence_ids"])):
                findings.append({"code": "claim_unsupported", "severity": "error",
                                 "message": "finding classified as fact without known evidence"})
        report = validate_plan(plan_doc, expected_tenant=tenant_id or "", expected_task_id=task_id or 0,
                               plan_tenant=(plan_tenant_id if plan_tenant_id is not None else tenant_id) or "",
                               plan_task_id=(plan_task_id if plan_task_id is not None else task_id) or 0,
                               known_evidence_ids=known)
        ev_out["validation"] = report.to_dict()
        for i in report.errors():
            findings.append({"code": f"validation:{i.code}", "severity": "error", "message": i.message, "path": i.path})
    except Exception as exc:                                # noqa: BLE001 - verifier must report, never raise
        return VerificationOutcome("error", ({"code": "verifier_error", "severity": "error",
                                              "message": type(exc).__name__},), ev_out, digest)
    ok = not any(f["severity"] == "error" for f in findings)
    return VerificationOutcome("pass" if ok else "fail", tuple(findings), ev_out, digest)


_CREATED = {"created", "task_created", "record_created", "task.created"}
_APPROVED = {"plan_approved", "approved", "task.plan_approved"}


def _op(e: Mapping) -> str:
    return str(e.get("operation") or e.get("type") or "")


def verify_execution_request(request_doc: dict, *, plan_doc: dict, approval: Mapping, events: Sequence[Mapping],
                             producer_principals: set[str]) -> VerificationOutcome:
    f: list[dict] = []

    def bad(code: str, msg: str) -> None:
        f.append({"code": code, "severity": "error", "message": msg})
    digest = plan_digest(plan_doc)
    if request_doc.get("plan_digest") != digest:
        bad("plan_digest_mismatch", "request digest differs from the plan digest")
    if approval.get("artifact_digest") != digest:
        bad("approval_digest_mismatch", "approval is bound to a different plan digest")
    want_target = f"{request_doc.get('task_id')}:v{request_doc.get('plan_version')}"
    if approval.get("target_id") != want_target:
        bad("approval_target_mismatch", "approval is bound to a different plan version")
    if approval.get("status") not in ("granted", "consumed"):
        bad("approval_not_granted", "approval is not granted")
    by = str(approval.get("decided_by") or "")
    kind = approval.get("decided_by_kind", "user")
    if not by or kind != "user" or by.startswith(("agent:", "service:")):
        bad("approver_not_human", "approver is not a human user")
    produced = {str(p) for p in producer_principals}
    if by in produced or f"user:{by}" in produced:
        bad("approver_is_producer", "approver is also a producer of the plan")
    if request_doc.get("status", "pending_execution_phase") != "pending_execution_phase":
        bad("request_status_invalid", "request must be pending_execution_phase")
    ops = [_op(e) for e in events]
    idx = {}
    for name, accepted in (("created", _CREATED), ("analysis_started", {"analysis_started"}),
                           ("plan_proposed", {"plan_proposed"}), ("plan_approved", _APPROVED)):
        pos = [i for i, o in enumerate(ops) if o in accepted]
        if not pos:
            bad("trace_incomplete", f"missing workflow event: {name}")
        else:
            idx[name] = pos[0]
    order = [idx[k] for k in ("created", "analysis_started", "plan_proposed", "plan_approved") if k in idx]
    if order != sorted(order):
        bad("trace_out_of_order", "workflow events are out of order")
    plan_caps = {c for s in plan_doc.get("steps", []) for c in s.get("required_capabilities", [])}
    req_caps = set(request_doc.get("capabilities", []))
    if not req_caps <= plan_caps:
        bad("capability_not_in_plan", "request asks for capabilities the plan does not contain")
    if req_caps & FORBIDDEN_CAPABILITIES or not req_caps <= (PHASE3_ALLOWED_CAPABILITIES | EXECUTION_CAPABILITIES):
        bad("capability_forbidden", "request contains forbidden or unknown capabilities")
    return VerificationOutcome("fail" if f else "pass", tuple(f), {"events_seen": ops}, digest)
