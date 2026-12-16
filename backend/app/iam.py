"""Tenant-aware RBAC/ABAC policy primitives with deny-by-default semantics."""
from __future__ import annotations

from dataclasses import dataclass


ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "owner": frozenset({
        "company.read", "company.manage", "members.read", "members.manage",
        "members.manage_admin", "members.suspend", "company.transfer_ownership", "security.read", "security.manage",
        "tasks.read", "tasks.create", "tasks.update", "tasks.approve", "tasks.delete", "tasks.manage",
        "crm.read", "crm.write", "crm.delete", "finance.read", "finance.write",
        "projects.read", "projects.write", "projects.delete", "products.read", "products.write", "products.delete",
        "agents.read", "agents.manage",
        "audit.read", "iam.read", "software.read", "software.write",
    }),
    "admin": frozenset({
        "company.read", "members.read", "members.manage", "security.read",
        "tasks.read", "tasks.create", "tasks.update", "tasks.approve", "tasks.delete", "tasks.manage",
        "crm.read", "crm.write", "crm.delete", "finance.read", "finance.write",
        "projects.read", "projects.write", "projects.delete", "products.read", "products.write", "products.delete",
        "agents.read", "agents.manage",
        "audit.read", "iam.read", "software.read", "software.write",
    }),
    "manager": frozenset({
        "company.read", "members.read", "tasks.read", "tasks.create", "tasks.update",
        "tasks.approve", "tasks.manage", "crm.read", "crm.write", "crm.delete", "finance.read",
        "projects.read", "projects.write", "projects.delete", "products.read", "products.write", "products.delete",
        "agents.read", "audit.read", "iam.read",
        "software.read", "software.write",
    }),
    "operator": frozenset({
        "company.read", "tasks.read", "tasks.create", "tasks.update",
        "crm.read", "crm.write", "projects.read", "products.read", "agents.read", "iam.read",
        "software.read",
    }),
    "viewer": frozenset({
        "company.read", "tasks.read", "crm.read", "projects.read", "products.read", "agents.read", "iam.read",
        "software.read",
    }),
}


@dataclass(frozen=True)
class AuthorizationDecision:
    allowed: bool
    reason: str


def effective_permissions(role: str) -> tuple[str, ...]:
    """Return a stable, sorted permission list; unknown roles receive no grants."""
    return tuple(sorted(ROLE_PERMISSIONS.get(role, frozenset())))


def authorize(
    *,
    role: str,
    permission: str,
    membership_company_id: int,
    requested_company_id: int,
    resource_company_id: int | None = None,
) -> AuthorizationDecision:
    """Evaluate role grant and tenant/resource attributes; fail closed on mismatch."""
    if membership_company_id != requested_company_id:
        return AuthorizationDecision(False, "membership_scope_mismatch")
    if resource_company_id is not None and resource_company_id != requested_company_id:
        return AuthorizationDecision(False, "resource_scope_mismatch")
    grants = ROLE_PERMISSIONS.get(role)
    if grants is None or permission not in grants:
        return AuthorizationDecision(False, "permission_denied")
    return AuthorizationDecision(True, "allowed")
