"""REST /api/v1 tenant kill switch for governed agent tool calls (increment 5).

Only the TENANT switch is exposed. The global switch has no HTTP endpoint on purpose: the IAM engine has no
platform-level (cross-tenant) permission, and a per-organization role must never be able to stop every tenant. The
global switch stays a break-glass library/operator action (ToolGateway.kill_global / PgKillSwitchStore.set_global).

Writes: permission `agents.manage` (owner, admin), authz event from the permission dependency, then the state change,
an audit event `agent.kill_switch.changed` and an outbox event `aurora.agent.kill_switch.changed.v1` in ONE
transaction on the RLS-scoped request session (persistent mode). In process-memory mode (no PostgreSQL kernel stores)
the state lives in this process only; the response says so (`persistence`).
"""
from __future__ import annotations

import logging
from typing import Callable

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from app.agent_kernel import AgentKernel, get_agent_kernel, mint_user_principal
from app.enterprise_core import TenantContext, append_audit_event, build_tenant_dependencies, enqueue_outbox_event
from app.kernel_stores import read_global_kill, read_tenant_kill, write_tenant_kill
from app.metrics import KILL_SWITCH_CHANGES

log = logging.getLogger("ai_business_os.kill_switch")


class KillSwitchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: bool
    reason: str = Field(min_length=3, max_length=500)


def create_kill_switch_router(current_user: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/v1/organizations/{organization_id}/agent-kill-switch",
                       tags=["agent-kill-switch-v1"])
    _tenant, require_permission = build_tenant_dependencies(current_user)

    def _state(ctx: TenantContext, kernel: AgentKernel) -> dict:
        if kernel.stores is not None:
            return {"active": read_tenant_kill(ctx.db, str(ctx.organization_id)),
                    "global_active": read_global_kill(ctx.db), "persistence": "database"}
        return {"active": kernel.memory_tenant_kill_active(ctx.organization_id), "global_active": None,
                "persistence": "process_memory"}

    @router.get("")
    def get_kill_switch(ctx: TenantContext = Depends(require_permission("agents.read")),
                        kernel: AgentKernel = Depends(get_agent_kernel)):
        """Tenant switch state; `global_active` is informational (read-only here; null in process-memory mode)."""
        return {"scope": "tenant", "organization_id": ctx.organization_id, **_state(ctx, kernel)}

    @router.put("")
    def set_kill_switch(body: KillSwitchIn, ctx: TenantContext = Depends(require_permission("agents.manage")),
                        kernel: AgentKernel = Depends(get_agent_kernel)):
        """Activate (`active: true`) or deactivate the tenant kill switch. Idempotent: setting the current state
        succeeds, is audited, and does not count as a change in the metric."""
        org, principal = str(ctx.organization_id), mint_user_principal(ctx)
        persistent = kernel.stores is not None
        if persistent:
            previous = write_tenant_kill(ctx.db, org, body.active)
        else:
            previous = kernel.memory_set_tenant_kill(ctx.organization_id, body.active, principal, body.reason)
        changed = previous != body.active
        details = {"scope": "tenant", "state": "on" if body.active else "off", "previous": "on" if previous else "off",
                   "changed": changed, "reason": body.reason,
                   "persistence": "database" if persistent else "process_memory"}
        try:
            append_audit_event(ctx.db, ctx.organization_id, ctx.user.id, "agent.kill_switch.changed", "kill_switch",
                               f"tenant:{org}", details)
            enqueue_outbox_event(ctx.db, ctx.organization_id, "aurora.agent.kill_switch.changed.v1", "kill_switch",
                                 f"tenant:{org}", {**details, "organization_id": ctx.organization_id,
                                                   "changed_by": str(principal)})
            ctx.db.commit()
        except BaseException:
            ctx.db.rollback()
            if not persistent:   # the DB state rolls back by itself; the in-process state must be restored
                kernel.memory_set_tenant_kill(ctx.organization_id, previous, principal, "rollback: audit failed")
            raise
        if changed:
            KILL_SWITCH_CHANGES.labels("tenant", "on" if body.active else "off").inc()
        log.log(logging.WARNING if body.active else logging.INFO, "tenant kill switch %s",
                "ACTIVATED" if body.active else "deactivated",
                extra={"event": "agent.kill_switch.changed", "scope": "tenant", "organization_id": ctx.organization_id,
                       "actor_user_id": ctx.user.id, "state": details["state"], "changed": changed})
        return {"scope": "tenant", "organization_id": ctx.organization_id, "active": body.active,
                "previous_active": previous, "changed": changed, "persistence": details["persistence"]}

    return router
