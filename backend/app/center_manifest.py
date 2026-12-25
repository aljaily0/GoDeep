"""Static capability manifest of the centers that EXIST in the backend (Phase 6, increment 4).

Only real or partial centers are listed, based on what is implemented today. Centers that do not exist (Mobile, Complex Systems)
or exist only as kernel libraries with no /api/v1 surface (SOC, Evolution, TVCP) are deliberately NOT listed here; they are named
as absent in docs/01-architecture/platform-architecture/API_CONTRACTS.md. `tests/test_api_v1_contracts.py` checks that every
route prefix, permission and event type below is real.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.event_contracts import FACTORY_EVENTS, TASK_OPERATIONS

Status = Literal["real", "partial"]
_ORG = "/api/v1/organizations/{organization_id}"

_ENGINEERING_TASK_OPS = (
    "analysis_started", "analysis_failed", "context_collected", "plan_proposed", "plan_validated", "plan_verified", "plan_ready",
    "plan_approved", "plan_changes_requested", "execution_requested", "execution_started", "workspace_prepared",
    "inference_recorded", "code_generated", "patch_validated", "build_completed", "tests_completed", "security_scanned",
    "verification_started", "verification_completed", "result_ready", "result_accepted", "result_rejected",
    "execution_failed", "execution_cancelled",
)
assert set(_ENGINEERING_TASK_OPS) <= set(TASK_OPERATIONS)


@dataclass(frozen=True)
class CenterCapability:
    key: str
    title: str
    status: Status
    route_prefixes: tuple[str, ...]          # /api/v1 prefixes (path templates) the center owns
    permissions: tuple[str, ...]             # app.iam permissions its routes require
    event_types: tuple[str, ...]             # event types it emits (each is a registered app.event_contracts contract)
    legacy_prefixes: tuple[str, ...] = ()    # pre-v1 routes kept as they are (documented as legacy)
    note: str = ""


CENTERS: tuple[CenterCapability, ...] = (
    CenterCapability(
        key="software_engineering", title="Software Engineering", status="real",
        route_prefixes=(f"{_ORG}/engineering",),
        permissions=("security.manage", "software.read", "tasks.create", "tasks.read", "tasks.update", "tasks.approve",
                     "tasks.manage"),
        event_types=("aurora.engineering.execution_requested.v1", "aurora.engineering.execution.started.v1",
                     "aurora.engineering.execution.completed.v1", "aurora.engineering.result.reviewed.v1",
                     *(f"aurora.task.{op}.v1" for op in _ENGINEERING_TASK_OPS)),
        legacy_prefixes=("/api/companies/{company_id}/software-projects",)),
    CenterCapability(
        key="ai_governance", title="AI Governance", status="real",
        route_prefixes=(f"{_ORG}/ai-policy", f"{_ORG}/ai-usage", f"{_ORG}/ai-providers", f"{_ORG}/ai-models",
                        f"{_ORG}/ai-egress-policy", f"{_ORG}/ai-egress-audit", f"{_ORG}/knowledge",
                        "/api/v1/platform/ai-providers"),
        permissions=("security.read", "security.manage", "tasks.update"),
        event_types=(),
        note="State changes are recorded in the tenant audit chain and ai_* append-only tables, not on the outbox."),
    CenterCapability(
        key="command_center", title="Command Center", status="partial",
        route_prefixes=(f"{_ORG}/tasks", f"{_ORG}/approvals", f"{_ORG}/audit-events", f"{_ORG}/agent-executions",
                        f"{_ORG}/agent-kill-switch", "/api/v1/platform/outbox"),
        permissions=("tasks.create", "tasks.read", "tasks.update", "tasks.approve", "tasks.manage", "audit.read", "agents.read",
                     "agents.manage"),
        event_types=("aurora.task.created.v1", "aurora.task.started.v1", "aurora.task.completed.v1", "aurora.task.approved.v1",
                     "aurora.task.rejected.v1", "aurora.task.cancelled.v1", "aurora.task.reopened.v1",
                     "aurora.approval.requested.v1", "aurora.approval.granted.v1", "aurora.approval.rejected.v1",
                     "aurora.approval.consumed.v1", "aurora.agent.execution.started.v1", "aurora.agent.execution.completed.v1",
                     "aurora.agent.execution.approved.v1", "aurora.agent.kill_switch.changed.v1"),
        note="Partial: governed task/approval/audit/agent-run surface; no separate dashboard API beyond these resources."),
    CenterCapability(
        key="software_factory", title="Software Product Manufacturing Center", status="partial",
        route_prefixes=(f"{_ORG}/factory",), permissions=("software.read", "software.write"),
        event_types=tuple(f"aurora.factory.{name}.v1" for name, _ in FACTORY_EVENTS),
        note="Partial (Increment B): product registry, versions, workflow DAG, station jobs, traceability and timeline. "
             "Requirements, prototypes, builds, verification and releases arrive in later increments."),
    CenterCapability(
        key="plm", title="PLM", status="partial", route_prefixes=(), permissions=(), event_types=(),
        legacy_prefixes=("/api/companies/{company_id}/products",),
        note="Partial: legacy product CRUD only; no /api/v1 surface and no events."),
)
CENTERS_BY_KEY = {c.key: c for c in CENTERS}
ABSENT_CENTERS = ("soc", "evolution", "tvcp", "mobile", "complex_systems")   # documented as absent; never given a manifest entry
