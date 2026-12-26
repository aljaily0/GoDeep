/**
 * TEST-ONLY fixture: a copy of backend/app/iam.py ROLE_PERMISSIONS, i.e. what GET .../iam/permissions returns per role.
 * The application never contains this table.
 */
export const PERMS_BY_ROLE: Record<string, readonly string[]> = {
  owner: ["company.read", "company.manage", "members.read", "members.manage", "members.manage_admin", "members.suspend", "company.transfer_ownership", "security.read", "security.manage", "tasks.read", "tasks.create", "tasks.update", "tasks.approve", "tasks.delete", "tasks.manage", "crm.read", "crm.write", "crm.delete", "finance.read", "finance.write", "projects.read", "projects.write", "projects.delete", "products.read", "products.write", "products.delete", "agents.read", "agents.manage", "audit.read", "iam.read", "software.read", "software.write"],
  admin: ["company.read", "members.read", "members.manage", "security.read", "tasks.read", "tasks.create", "tasks.update", "tasks.approve", "tasks.delete", "tasks.manage", "crm.read", "crm.write", "crm.delete", "finance.read", "finance.write", "projects.read", "projects.write", "projects.delete", "products.read", "products.write", "products.delete", "agents.read", "agents.manage", "audit.read", "iam.read", "software.read", "software.write"],
  manager: ["company.read", "members.read", "tasks.read", "tasks.create", "tasks.update", "tasks.approve", "tasks.manage", "crm.read", "crm.write", "crm.delete", "finance.read", "projects.read", "projects.write", "projects.delete", "products.read", "products.write", "products.delete", "agents.read", "audit.read", "iam.read", "software.read", "software.write"],
  operator: ["company.read", "tasks.read", "tasks.create", "tasks.update", "crm.read", "crm.write", "projects.read", "products.read", "agents.read", "iam.read", "software.read"],
  viewer: ["company.read", "tasks.read", "crm.read", "projects.read", "products.read", "agents.read", "iam.read", "software.read"],
};
export const canFor = (role: string) => (permission: string) => (PERMS_BY_ROLE[role] ?? []).includes(permission);
