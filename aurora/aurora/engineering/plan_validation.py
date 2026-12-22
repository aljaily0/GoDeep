"""Deterministic, model-free plan validation. A plan with any error-severity issue is NOT valid."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from aurora.ai_gateway.validation import validate
from aurora.swe_patch import UnsafePath, safe_relpath
from aurora.swe_verifiers import is_protected_path

from .schemas import ENGINEERING_PLAN_DOC_VERSION, PLAN_SCHEMA

PHASE3_ALLOWED_CAPABILITIES = frozenset({"repository.read", "code.analyze"})
EXECUTION_CAPABILITIES = frozenset({"repository.write_patch", "build.run", "test.run", "dependency.install"})
FORBIDDEN_CAPABILITIES = frozenset({"shell.exec", "network.egress", "secrets.read", "git.push", "git.merge", "deploy",
                                    "production.access", "approval.grant"})
KNOWN_PERMISSIONS = frozenset({"repository.read", "repository.write", "build.execute", "test.execute",
                               "dependency.install"})
VALIDATOR_ID = "aurora.engineering.plan_validation/1"
EXTRA_DOC_KEYS = frozenset({"doc_version", "intent", "requirements", "claims", "provenance"})
_ID = {"R": re.compile(r"^R\d+$"), "S": re.compile(r"^S\d+$"), "A": re.compile(r"^A\d+$")}


@dataclass(frozen=True)
class PlanLimits:
    max_steps: int = 30
    max_files_changed: int = 200
    max_depends: int = 10


@dataclass(frozen=True)
class ValidationIssue:
    code: str
    path: str
    message: str
    severity: Literal["error", "warning"] = "error"


@dataclass(frozen=True)
class ValidationReport:
    valid: bool
    issues: tuple[ValidationIssue, ...]
    plan_digest: str
    validator: str = VALIDATOR_ID

    def to_dict(self) -> dict:
        return {"valid": self.valid, "plan_digest": self.plan_digest, "validator": self.validator,
                "issues": [{"code": i.code, "path": i.path, "message": i.message, "severity": i.severity}
                           for i in self.issues]}

    def errors(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.severity == "error"]


def plan_digest(plan_doc: dict) -> str:
    return hashlib.sha256(json.dumps(plan_doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                          .encode("utf-8")).hexdigest()


def plan_core(plan_doc: dict) -> dict:
    """The schema-governed part of a plan document (per-component ``unverified`` flags removed)."""
    core = {k: plan_doc[k] for k in PLAN_SCHEMA["properties"] if k in plan_doc}
    if isinstance(core.get("affected_components"), list):
        core["affected_components"] = [{k: v for k, v in c.items() if k != "unverified"} if isinstance(c, dict) else c
                                       for c in core["affected_components"]]
    return core


def validate_plan(plan_doc: dict, *, expected_tenant: str, expected_task_id: int, plan_tenant: str, plan_task_id: int,
                  known_evidence_ids: set[str], limits: PlanLimits = PlanLimits()) -> ValidationReport:
    issues: list[ValidationIssue] = []

    def err(code: str, path: str, msg: str) -> None:
        issues.append(ValidationIssue(code, path, msg, "error"))

    def warn(code: str, path: str, msg: str) -> None:
        issues.append(ValidationIssue(code, path, msg, "warning"))

    digest = plan_digest(plan_doc) if isinstance(plan_doc, dict) else ""

    def done() -> ValidationReport:
        return ValidationReport(not any(i.severity == "error" for i in issues), tuple(issues), digest)

    if not isinstance(plan_doc, dict):
        err("schema_invalid", "$", "plan must be an object")
        return done()
    if plan_tenant != expected_tenant:
        err("tenant_mismatch", "$", "plan tenant differs from the expected tenant")
    if plan_task_id != expected_task_id:
        err("task_mismatch", "$", "plan task differs from the expected task")
    if plan_doc.get("doc_version") != ENGINEERING_PLAN_DOC_VERSION:
        err("doc_version_invalid", "$.doc_version", "unsupported plan document version")
    for k in plan_doc:
        if k not in PLAN_SCHEMA["properties"] and k not in EXTRA_DOC_KEYS:
            err("schema_invalid", f"$.{k}", "unexpected field")
    for msg in validate(PLAN_SCHEMA, plan_core(plan_doc)):
        err("schema_invalid", msg.split(":")[0], msg)
    if any(i.code == "schema_invalid" for i in issues):
        return done()                                       # structural checks below assume the schema holds

    reqs = plan_doc.get("requirements")
    if not isinstance(reqs, list) or not reqs:
        err("requirements_missing", "$.requirements", "plan carries no requirements")
        reqs = []
    req_ids = {r.get("id") for r in reqs if isinstance(r, dict)}
    for i, r in enumerate(reqs):
        if not isinstance(r, dict) or not _ID["R"].match(str(r.get("id", ""))):
            err("id_invalid", f"$.requirements[{i}]", "requirement id must look like R1")
    if not plan_doc["objective"].strip():
        err("field_empty", "$.objective", "objective is empty")
    for f in ("steps", "acceptance_criteria", "verification_strategy"):
        if not plan_doc[f]:
            err("field_empty", f"$.{f}", f"{f} must not be empty")

    steps = plan_doc["steps"]
    if len(steps) > limits.max_steps:
        err("resource_limit_exceeded", "$.steps", "too many steps")
    ids = [s["id"] for s in steps]
    for i, s in enumerate(steps):
        if not _ID["S"].match(s["id"]):
            err("id_invalid", f"$.steps[{i}].id", "step id must look like S1")
    if len(set(ids)) != len(ids):
        err("duplicate_step_id", "$.steps", "step ids are not unique")
    idset = set(ids)
    graph: dict[str, list[str]] = {}
    referenced: set[str] = set()
    for i, s in enumerate(steps):
        p = f"$.steps[{i}]"
        if len(s["depends_on"]) > limits.max_depends:
            err("resource_limit_exceeded", f"{p}.depends_on", "too many dependencies")
        deps = []
        for d in s["depends_on"]:
            if d == s["id"]:
                err("self_dependency", f"{p}.depends_on", "step depends on itself")
            elif d not in idset:
                err("dependency_unknown", f"{p}.depends_on", "dependency refers to a missing step")
            else:
                deps.append(d)
        graph[s["id"]] = deps
        crit = [c for c in s["verification_criteria"] if isinstance(c, str) and c.strip()]
        if not crit:
            err("verification_coverage_missing", f"{p}.verification_criteria", "step has no verification criteria")
            if s["risk_level"] in ("high", "critical"):
                err("high_risk_unverified", p, "high/critical risk step without verification criteria")
        for c in s["required_capabilities"]:
            if c in FORBIDDEN_CAPABILITIES:
                err("capability_forbidden", f"{p}.required_capabilities", f"forbidden capability {c}")
            elif c in EXECUTION_CAPABILITIES:
                warn("requires_execution_phase", f"{p}.required_capabilities", f"{c} is only available in a later phase")
            elif c not in PHASE3_ALLOWED_CAPABILITIES:
                err("capability_unknown", f"{p}.required_capabilities", f"unknown capability {c[:40]}")
        for c in s["required_permissions"]:
            if c not in KNOWN_PERMISSIONS:
                err("permission_unknown", f"{p}.required_permissions", f"unknown permission {c[:40]}")
        for r in s["requirement_ids"]:
            (referenced.add(r) if r in req_ids else err("requirement_unknown", f"{p}.requirement_ids", "unknown requirement id"))
    # cycle detection (Kahn)
    indeg = {n: len(d) for n, d in graph.items()}
    queue = [n for n, v in indeg.items() if v == 0]
    seen = 0
    while queue:
        n = queue.pop()
        seen += 1
        for m, d in graph.items():
            if n in d:
                indeg[m] -= 1
                if indeg[m] == 0:
                    queue.append(m)
    if seen < len(graph):
        err("dependency_cycle", "$.steps", "dependency cycle among: " + ",".join(sorted(n for n, v in indeg.items() if v > 0)))

    for i, a in enumerate(plan_doc["acceptance_criteria"]):
        if not _ID["A"].match(a["id"]):
            err("id_invalid", f"$.acceptance_criteria[{i}].id", "acceptance id must look like A1")
        for r in a["requirement_ids"]:
            (referenced.add(r) if r in req_ids else err("requirement_unknown", f"$.acceptance_criteria[{i}]",
                                                         "acceptance criterion references an unknown requirement"))
    for r in sorted(req_ids - referenced):
        err("requirement_uncovered", "$.requirements", f"requirement {r} is not covered by any step or acceptance criterion")

    est = plan_doc["resource_estimate"]["estimated_files_changed"]
    if est < 0 or est > limits.max_files_changed:
        err("resource_limit_exceeded", "$.resource_estimate", "estimated files changed out of bounds")

    def check_paths(group: str, items: list) -> None:
        for i, it in enumerate(items):
            for pth in it["paths"]:
                try:
                    safe_relpath(pth)
                except UnsafePath:
                    err("path_invalid", f"$.{group}[{i}].paths", "path is not a safe repository-relative path")
                    continue
                if is_protected_path(pth) and group == "proposed_changes":
                    warn("path_protected", f"$.{group}[{i}].paths", "change touches a protected path; needs explicit review")
    check_paths("affected_components", plan_doc["affected_components"])
    check_paths("proposed_changes", plan_doc["proposed_changes"])
    cited = [e for f in plan_doc["findings"] for e in f["evidence_ids"]] + \
            [e for c in plan_doc["affected_components"] for e in c["evidence_ids"]]
    for e in sorted(set(cited) - set(known_evidence_ids)):
        warn("evidence_unknown", "$.findings", f"evidence id {e[:20]} is not known to the collector")
    return done()
