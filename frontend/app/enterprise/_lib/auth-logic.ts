/**
 * Pure logic for the sign-in screen (/) and the password-reset page (/reset-password).
 * The classic login contract is preserved exactly: form-encoded username/password to /api/auth/login, then /api/me, then the
 * three sessionStorage keys below (the enterprise SessionProvider reads the same keys).
 */
export const SESSION_TOKEN_KEY = "abos_token";
export const SESSION_COMPANY_KEY = "abos_company";
export const SESSION_ROLE_KEY = "abos_role";
export const MIN_PASSWORD = 12;

/** Body of POST /api/auth/login. `mfa_code` is sent only when the user typed one (the old form never sent it). */
export function loginFormBody(email: string, password: string, mfaCode = ""): URLSearchParams {
  const p = new URLSearchParams({ username: email, password });
  if (mfaCode.trim()) p.set("mfa_code", mfaCode.trim());
  return p;
}

export type AuthFailureKind = "credentials" | "rate_limited" | "service" | "network" | "no_company" | "invalid_request" | "other";
export interface AuthFailure { kind: AuthFailureKind; status: number; title?: string; detail?: string; correlationId?: string }

/**
 * Classifies a failed auth response. The backend answers `{detail: "..."}` (legacy) or RFC 9457 problem+json
 * (`title`, `detail`, `correlation_id`); validation errors (422) carry a list in `detail`, which is never shown raw.
 */
export function classifyAuthFailure(status: number, body: unknown): AuthFailure {
  const b = (body && typeof body === "object" ? body : {}) as Record<string, unknown>;
  const detail = typeof b.detail === "string" && b.detail.trim() ? b.detail : undefined;
  const title = typeof b.title === "string" ? b.title : undefined;
  const correlationId = typeof b.correlation_id === "string" ? b.correlation_id : undefined;
  const base = { status, title, detail, correlationId };
  if (status === 0) return { ...base, kind: "network", detail: undefined };
  if (status === 401 || status === 403) return { ...base, kind: "credentials" };
  if (status === 429) return { ...base, kind: "rate_limited" };
  if (status === 422 || status === 400) return { ...base, kind: "invalid_request", detail: status === 422 ? undefined : detail };
  if (status >= 500) return { ...base, kind: "service" };
  return { ...base, kind: "other" };
}

export type PasswordProblem = "mismatch" | "short" | null;
/** Same checks, same order, as the classic reset page. */
export function validateNewPassword(password: string, confirm: string): PasswordProblem {
  if (password !== confirm) return "mismatch";
  if (password.length < MIN_PASSWORD) return "short";
  return null;
}

export function resetTokenFromSearch(search: string): string {
  return new URLSearchParams(search).get("token") || "";
}

/** The login is allowed to proceed only when the account belongs to at least one company. */
export function pickFirstCompany<T extends { id: number; role: string }>(companies: T[] | undefined | null): T | null {
  return companies && companies.length ? companies[0] : null;
}

/** Public SSO configuration from GET /api/auth/oidc/config; anything unexpected means "disabled" (fail closed). */
export function parseOidcConfig(body: unknown): { enabled: boolean; displayName: string | null } {
  const b = (body && typeof body === "object" ? body : {}) as Record<string, unknown>;
  const name = typeof b.display_name === "string" && b.display_name.trim() ? b.display_name.trim().slice(0, 60) : null;
  return { enabled: b.enabled === true, displayName: name };
}

/** The one-time SSO code travels in the URL fragment (never the query string, so it is not sent to servers or logs). */
export function oidcCodeFromHash(hash: string): string {
  const code = new URLSearchParams(hash.replace(/^#/, "")).get("code") || "";
  return /^[A-Za-z0-9_-]{10,256}$/.test(code) ? code : "";
}
