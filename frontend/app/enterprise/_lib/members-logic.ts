/**
 * Pure logic for the members & invitations centre and the invitation-accept page.
 * Everything here mirrors the backend routes in backend/app/api.py (members list/status, invitations create/list/revoke/accept);
 * the UI only hides what the permission list does not allow - the backend still enforces every rule.
 */
export type InviteRole = "admin" | "manager" | "operator" | "viewer";
/** Order shown in the role selector. "owner" is never invitable (ownership moves only by protected transfer). */
export const INVITE_ROLES: readonly InviteRole[] = ["viewer", "operator", "manager", "admin"];

/** Roles the current user may grant: members.manage is required for any; "admin" additionally needs members.manage_admin. */
export function inviteRoleOptions(can: (permission: string) => boolean): InviteRole[] {
  if (!can("members.manage")) return [];
  return INVITE_ROLES.filter((r) => r !== "admin" || can("members.manage_admin"));
}

export const EXPIRY_CHOICES_HOURS = [24, 72, 168, 336, 720] as const; // backend allows 1..720, default 168

const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
export type InviteCheck = "ok" | "email_empty" | "email_invalid" | "role_not_allowed";
export function checkInvite(email: string, role: string, allowed: readonly string[]): InviteCheck {
  const e = email.trim();
  if (!e) return "email_empty";
  if (e.length > 254 || !EMAIL_RE.test(e)) return "email_invalid";
  if (!allowed.includes(role)) return "role_not_allowed";
  return "ok";
}
export function inviteBody(email: string, role: InviteRole, expiresInHours: number): { email: string; role: InviteRole; expires_in_hours: number } {
  const h = Number.isFinite(expiresInHours) ? Math.min(720, Math.max(1, Math.floor(expiresInHours))) : 168;
  return { email: email.trim().toLowerCase(), role, expires_in_hours: h };
}

export interface MemberRow { user_id: number; email: string; full_name: string; role: string; is_active: boolean; status: string }
export interface InvitationRow { id: number; email: string; role: string; status: string; invited_by: number | null; expires_at: string; created_at: string }
export interface InvitationCreated extends InvitationRow { token: string; message?: string }

/** Whether the "suspend/reactivate" action is offered for a member: needs members.suspend, never self, never the owner. */
export function canChangeStatus(can: (p: string) => boolean, meId: number | null | undefined, m: Pick<MemberRow, "user_id" | "role">): boolean {
  return can("members.suspend") && m.user_id !== meId && m.role !== "owner";
}
/** Revoking an admin invitation needs members.manage_admin as well (backend rule). */
export function canRevoke(can: (p: string) => boolean, inv: Pick<InvitationRow, "role" | "status">): boolean {
  return can("members.manage") && inv.status === "pending" && (inv.role !== "admin" || can("members.manage_admin"));
}
export const statusBody = (isActive: boolean) => ({ is_active: isActive });
export const memberStatusOf = (m: Pick<MemberRow, "status">): "active" | "suspended" | "other" =>
  m.status === "active" ? "active" : m.status === "suspended" ? "suspended" : "other";

/** Defensive parsing of list bodies: anything not an array of the expected objects is rejected (null). */
export function parseMembers(body: unknown): MemberRow[] | null {
  if (!Array.isArray(body)) return null;
  const out: MemberRow[] = [];
  for (const x of body) {
    if (!x || typeof x !== "object") return null;
    const r = x as Record<string, unknown>;
    if (typeof r.user_id !== "number" || typeof r.email !== "string" || typeof r.role !== "string") return null;
    out.push({ user_id: r.user_id, email: r.email, full_name: typeof r.full_name === "string" ? r.full_name : "", role: r.role,
      is_active: r.is_active === true, status: typeof r.status === "string" ? r.status : (r.is_active === true ? "active" : "suspended") });
  }
  return out;
}
export function parseInvitations(body: unknown): InvitationRow[] | null {
  if (!Array.isArray(body)) return null;
  const out: InvitationRow[] = [];
  for (const x of body) {
    if (!x || typeof x !== "object") return null;
    const r = x as Record<string, unknown>;
    if (typeof r.id !== "number" || typeof r.email !== "string" || typeof r.role !== "string") return null;
    out.push({ id: r.id, email: r.email, role: r.role, status: typeof r.status === "string" ? r.status : "pending",
      invited_by: typeof r.invited_by === "number" ? r.invited_by : null,
      expires_at: typeof r.expires_at === "string" ? r.expires_at : "", created_at: typeof r.created_at === "string" ? r.created_at : "" });
  }
  return out;
}
export function parseInvitationCreated(body: unknown): InvitationCreated | null {
  const [row] = parseInvitations([body]) ?? [];
  const tok = (body as { token?: unknown } | null)?.token;
  if (!row || typeof tok !== "string" || !tok) return null;
  return { ...row, token: tok };
}

/* ---------- accept page ---------- */
export const ACCEPT_PATH = "/invitations/accept";
/** Backend InvitationAcceptIn: token is 32..200 characters. */
export const TOKEN_MIN = 32, TOKEN_MAX = 200;
const TOKEN_RE = /^[A-Za-z0-9_-]+$/; // secrets.token_urlsafe alphabet

/** Reads `token=...` from a URL fragment (`#token=abc`). The query string is deliberately NOT consulted (it would reach servers and logs). */
export function tokenFromHash(hash: string): string | null {
  const h = hash.startsWith("#") ? hash.slice(1) : hash;
  if (!h) return null;
  const v = new URLSearchParams(h).get("token")?.trim() ?? "";
  return validToken(v) ? v : null;
}
export function validToken(v: string): boolean { return v.length >= TOKEN_MIN && v.length <= TOKEN_MAX && TOKEN_RE.test(v); }
/** Absolute acceptance link: the token travels in the fragment, which browsers never send to any server. */
export function acceptLink(origin: string, token: string): string { return `${origin.replace(/\/$/, "")}${ACCEPT_PATH}#token=${encodeURIComponent(token)}`; }
/** Same page, token removed (used with history.replaceState so it does not stay in the address bar / history). */
export function stripFragment(pathname: string, search: string): string { return `${pathname}${search}`; }

export type AcceptFailure = "not_found" | "gone" | "conflict" | "unauthorized" | "forbidden" | "invalid" | "service" | "network" | "other";
/** Backend answers: 404 unknown token or e-mail mismatch; 410 expired/revoked/used; 409 already a member; 401 not signed in; 422 malformed token. */
export function classifyAcceptFailure(status: number): AcceptFailure {
  if (status === 0) return "network";
  if (status === 404) return "not_found";
  if (status === 410) return "gone";
  if (status === 409) return "conflict";
  if (status === 401) return "unauthorized";
  if (status === 403) return "forbidden";
  if (status === 400 || status === 422) return "invalid";
  if (status >= 500) return "service";
  return "other";
}
export function parseAccepted(body: unknown): { company_id: number; role: string } | null {
  if (!body || typeof body !== "object") return null;
  const b = body as { company_id?: unknown; role?: unknown; status?: unknown };
  return typeof b.company_id === "number" && typeof b.role === "string" && b.status === "accepted" ? { company_id: b.company_id, role: b.role } : null;
}

/** Translation key for the failures of the members/invitations calls that deserve a plain explanation (null = show the server problem as is). */
export function memberFailureKey(status: number): string | null {
  if (status === 403) return "mb_err_403";
  if (status === 404) return "mb_err_404";
  if (status === 409) return "mb_err_409";
  if (status === 422) return "mb_err_422";
  return null;
}

/* ---------- "why can't I" explanations (display only; the backend enforces every rule) ---------- */
export type MemberActionBlock = "self" | "owner" | "permission";
/** Why no suspend/reactivate button is offered for this member; null when it is offered. */
export function memberActionBlock(can: (p: string) => boolean, meId: number | null | undefined, m: Pick<MemberRow, "user_id" | "role">): MemberActionBlock | null {
  if (canChangeStatus(can, meId, m)) return null;
  if (m.user_id === meId) return "self";
  if (m.role === "owner") return "owner";
  return "permission";
}
export type RevokeBlock = "permission" | "admin_permission" | "not_pending";
export function revokeBlock(can: (p: string) => boolean, inv: Pick<InvitationRow, "role" | "status">): RevokeBlock | null {
  if (canRevoke(can, inv)) return null;
  if (inv.status !== "pending") return "not_pending";
  if (!can("members.manage")) return "permission";
  return "admin_permission";
}
export const MEMBER_RIGHTS = [
  { id: "invite", permission: "members.manage" },
  { id: "invite_admin", permission: "members.manage_admin" },
  { id: "suspend", permission: "members.suspend" },
] as const;
export const memberRights = (can: (p: string) => boolean) => MEMBER_RIGHTS.map((r) => ({ ...r, allowed: can(r.permission) }));
export const memberStatusTone = (s: "active" | "suspended" | "other"): "success" | "warning" | "neutral" =>
  s === "active" ? "success" : s === "suspended" ? "warning" : "neutral";
export function directoryCounts(members: MemberRow[], invites: InvitationRow[] | null) {
  return {
    total: members.length,
    active: members.filter((m) => memberStatusOf(m) === "active").length,
    suspended: members.filter((m) => memberStatusOf(m) === "suspended").length,
    pending: invites ? invites.filter((i) => i.status === "pending").length : null,
  };
}
