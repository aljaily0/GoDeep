/**
 * UI gating from the backend's effective permissions (GET /api/companies/{id}/iam/permissions, needs iam.read).
 * There is NO frontend role->permission mirror any more: the list the backend returns for the current company is the
 * only source for hiding/disabling controls. It fails closed: while loading, or if the request failed or the answer
 * is malformed, every permission check is false. The backend remains the real authority (403 problem+json on every
 * action); this is UI-only.
 */
export type PermStatus = "idle" | "loading" | "ready" | "error";
export interface PermState { status: PermStatus; companyId: number | null; permissions: ReadonlySet<string> }

export const PERMS_IDLE: PermState = { status: "idle", companyId: null, permissions: new Set() };
export const permsLoading = (companyId: number): PermState => ({ status: "loading", companyId, permissions: new Set() });
export const permsError = (companyId: number | null): PermState => ({ status: "error", companyId, permissions: new Set() });

/**
 * Validate the response body. Returns null when it is not exactly what we expect (so the caller fails closed):
 * an object whose company_id matches the requested company and whose permissions is an array of strings.
 */
export function parsePermissions(body: unknown, companyId: number): ReadonlySet<string> | null {
  if (!body || typeof body !== "object") return null;
  const b = body as { company_id?: unknown; permissions?: unknown };
  if (b.company_id !== companyId) return null;
  if (!Array.isArray(b.permissions) || !b.permissions.every((p) => typeof p === "string")) return null;
  return new Set(b.permissions as string[]);
}

export const permsReady = (companyId: number, permissions: ReadonlySet<string>): PermState => ({ status: "ready", companyId, permissions });

/** True only when the permissions are loaded for `companyId` and include `permission`. */
export function hasPermission(state: PermState, companyId: number | null, permission: string): boolean {
  return state.status === "ready" && companyId !== null && state.companyId === companyId && state.permissions.has(permission);
}
