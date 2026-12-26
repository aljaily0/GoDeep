/**
 * TEST-ONLY fixture: what GET /api/companies/{id}/iam/permissions returns per role (copied from backend iam.py for the
 * navigation tests). The application no longer contains this table; it reads the list from the backend.
 */
export const ROLE_FIXTURE: Record<string, string[]> = {
  owner: ["company.read", "company.manage", "members.read", "members.manage", "members.manage_admin", "security.read",
    "security.manage", "tasks.read", "tasks.create", "tasks.update", "tasks.approve", "tasks.delete", "crm.read", "crm.write",
    "finance.read", "finance.write", "projects.read", "projects.write", "agents.read", "agents.manage", "audit.read", "iam.read", "software.read", "software.write"],
  admin: ["company.read", "members.read", "members.manage", "security.read", "tasks.read", "tasks.create", "tasks.update",
    "tasks.approve", "tasks.delete", "crm.read", "crm.write", "finance.read", "finance.write", "projects.read",
    "projects.write", "agents.read", "agents.manage", "audit.read", "iam.read", "software.read", "software.write"],
  manager: ["company.read", "members.read", "tasks.read", "tasks.create", "tasks.update", "tasks.approve", "crm.read",
    "crm.write", "finance.read", "projects.read", "projects.write", "agents.read", "audit.read", "iam.read", "software.read",
    "software.write"],
  operator: ["company.read", "tasks.read", "tasks.create", "tasks.update", "crm.read", "crm.write", "projects.read",
    "agents.read", "iam.read", "software.read"],
  viewer: ["company.read", "tasks.read", "crm.read", "projects.read", "agents.read", "iam.read", "software.read"],
};
