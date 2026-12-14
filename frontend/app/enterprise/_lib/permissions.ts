import type { Role } from "./types";

/**
 * UI-only mirror of backend/app/iam.py ROLE_PERMISSIONS, used to hide/disable controls.
 * The backend is the only authority: every action is still enforced server-side (403 problem+json).
 * The backend does not expose a permissions endpoint for /api/v1, so this must be kept in sync by hand.
 */
const ROLE_PERMISSIONS: Record<Role, readonly string[]> = {
  owner: ["company.read", "company.manage", "members.read", "members.manage", "members.manage_admin", "security.read",
    "security.manage", "tasks.read", "tasks.create", "tasks.update", "tasks.approve", "tasks.delete", "crm.read", "crm.write",
    "finance.read", "finance.write", "projects.read", "projects.write", "agents.read", "agents.manage", "audit.read", "iam.read"],
  admin: ["company.read", "members.read", "members.manage", "security.read", "tasks.read", "tasks.create", "tasks.update",
    "tasks.approve", "tasks.delete", "crm.read", "crm.write", "finance.read", "finance.write", "projects.read",
    "projects.write", "agents.read", "agents.manage", "audit.read", "iam.read"],
  manager: ["company.read", "members.read", "tasks.read", "tasks.create", "tasks.update", "tasks.approve", "crm.read",
    "crm.write", "finance.read", "projects.read", "projects.write", "agents.read", "audit.read", "iam.read"],
  operator: ["company.read", "tasks.read", "tasks.create", "tasks.update", "crm.read", "crm.write", "projects.read",
    "agents.read", "iam.read"],
  viewer: ["company.read", "tasks.read", "crm.read", "projects.read", "agents.read", "iam.read"],
};

export function can(role: string | undefined | null, permission: string): boolean {
  if (!role) return false;
  return (ROLE_PERMISSIONS[role as Role] ?? []).includes(permission);
}
