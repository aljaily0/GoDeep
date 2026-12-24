import type { ProblemBody } from "./types";

/** Same-origin proxy path (see next.config.mjs) avoids CORS limits on Idempotency-Key. Override for direct access. */
export const DEFAULT_API_BASE = "/backend-proxy";

export class ApiProblemError extends Error {
  readonly status: number;
  readonly title: string;
  readonly detail: string;
  readonly code?: string;
  readonly correlationId?: string;
  readonly errors?: ProblemBody["errors"];
  /** Optional RFC 9457 extension member: stable denial reason codes (e.g. egress firewall). Never request text. */
  readonly reasons?: string[];
  readonly isProblemJson: boolean;
  constructor(status: number, p: { title?: string; detail?: string; code?: string; correlationId?: string;
    errors?: ProblemBody["errors"]; reasons?: string[]; isProblemJson?: boolean }) {
    super(p.detail || p.title || `HTTP ${status}`);
    this.name = "ApiProblemError";
    this.status = status;
    this.title = p.title || `HTTP ${status}`;
    this.detail = p.detail || "";
    this.code = p.code;
    this.correlationId = p.correlationId;
    this.errors = p.errors;
    this.reasons = p.reasons;
    this.isProblemJson = !!p.isProblemJson;
  }
}

/** Matches the backend regex ^[A-Za-z0-9._:-]{8,200}$ . */
export function newIdempotencyKey(): string {
  const c = (globalThis as { crypto?: Crypto }).crypto;
  const id = c?.randomUUID ? c.randomUUID()
    : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}-${Math.random().toString(36).slice(2)}`;
  return `ui-${id}`;
}

export type Query = Record<string, string | number | undefined | null>;

export function buildQuery(q?: Query): string {
  if (!q) return "";
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(q)) if (v !== undefined && v !== null && v !== "") p.set(k, String(v));
  const s = p.toString();
  return s ? `?${s}` : "";
}

export interface ClientOptions {
  baseUrl?: string;
  getToken: () => string | null | undefined;
  onUnauthorized?: () => void;
  fetchImpl?: typeof fetch;
}
export interface RequestOptions { query?: Query; body?: unknown; idempotencyKey?: string; signal?: AbortSignal }

export interface ApiClient {
  get<T>(path: string, o?: RequestOptions): Promise<T>;
  /** POST; if `idempotent` is true (or a key is given) an Idempotency-Key header is sent. Reuse the same key to retry. */
  post<T>(path: string, o?: RequestOptions & { idempotent?: boolean }): Promise<T>;
  /** Added for the classic business endpoints (/api/companies/...), which update with PATCH and remove with DELETE. */
  patch<T>(path: string, o?: RequestOptions): Promise<T>;
  /** PUT (agent kill switch). */
  put<T>(path: string, o?: RequestOptions): Promise<T>;
  del<T>(path: string, o?: RequestOptions): Promise<T>;
  /** POST whose successful answer is a file (the classic ZIP export); errors are parsed exactly like the JSON calls. */
  postBlob(path: string, o?: RequestOptions): Promise<Blob>;
}

async function toProblem(res: Response): Promise<ApiProblemError> {
  const headerCid = res.headers.get("X-Correlation-ID") || undefined;
  let body: unknown = null;
  try { body = await res.json(); } catch { /* non-JSON error body */ }
  const b = (body && typeof body === "object" ? body : {}) as ProblemBody & { detail?: unknown; reasons?: unknown };
  const reasons = Array.isArray(b.reasons) ? b.reasons.filter((r): r is string => typeof r === "string") : undefined;
  const ct = res.headers.get("content-type") || "";
  const isProblem = ct.includes("problem+json") || typeof b.title === "string";
  // Legacy {"detail": ...} bodies may carry a string or a list (FastAPI validation) - flatten defensively.
  const detail = typeof b.detail === "string" ? b.detail
    : Array.isArray(b.detail) ? JSON.stringify(b.detail) : undefined;
  return new ApiProblemError(res.status, {
    title: b.title, detail, code: b.code, correlationId: b.correlation_id || headerCid, errors: b.errors, reasons,
    isProblemJson: isProblem,
  });
}

export function createApiClient(opts: ClientOptions): ApiClient {
  const base = (opts.baseUrl ?? DEFAULT_API_BASE).replace(/\/$/, "");
  const f = opts.fetchImpl ?? ((...a: Parameters<typeof fetch>) => fetch(...a));

  async function request<T>(method: string, path: string, o: RequestOptions & { idempotent?: boolean; as?: "json" | "blob" } = {}): Promise<T> {
    const headers: Record<string, string> = { Accept: "application/json, application/problem+json" };
    const token = opts.getToken();
    if (token) headers.Authorization = `Bearer ${token}`;
    if (o.body !== undefined) headers["Content-Type"] = "application/json";
    if (method === "POST" && (o.idempotent || o.idempotencyKey)) headers["Idempotency-Key"] = o.idempotencyKey ?? newIdempotencyKey();
    let res: Response;
    try {
      res = await f(base + path + buildQuery(o.query), {
        method, headers, signal: o.signal, body: o.body !== undefined ? JSON.stringify(o.body) : undefined,
      });
    } catch (e) {
      if ((e as Error)?.name === "AbortError") throw e;
      throw new ApiProblemError(0, { title: "Network error", detail: "Could not reach the server.", code: "network_error" });
    }
    if (!res.ok) {
      const err = await toProblem(res);
      if (res.status === 401) opts.onUnauthorized?.();
      throw err;
    }
    if (res.status === 204) return undefined as T;
    if (o.as === "blob") return (await res.blob()) as unknown as T;
    return (await res.json()) as T;
  }

  return {
    get: (p, o) => request("GET", p, o),
    post: (p, o) => request("POST", p, o),
    patch: (p, o) => request("PATCH", p, o),
    put: (p, o) => request("PUT", p, o),
    del: (p, o) => request("DELETE", p, o),
    postBlob: (p, o) => request<Blob>("POST", p, { ...o, as: "blob" }),
  };
}

/** Classic business endpoints (customers, projects, products, finance, software-projects) are keyed by company id. */
export const companyPath = (companyId: number | string, suffix = "") => `/api/companies/${companyId}${suffix}`;
export const orgPath = (orgId: number | string, suffix = "") => `/api/v1/organizations/${orgId}${suffix}`;

/** Follow next_cursor until exhausted or maxPages reached (guards against runaway loops). */
export async function fetchAllPages<T>(
  fetchPage: (cursor: string | null) => Promise<{ items: T[]; next_cursor: string | null }>, maxPages = 20,
): Promise<{ items: T[]; truncated: boolean }> {
  const items: T[] = [];
  let cursor: string | null = null;
  for (let i = 0; i < maxPages; i++) {
    const page = await fetchPage(cursor);
    items.push(...page.items);
    if (!page.next_cursor) return { items, truncated: false };
    cursor = page.next_cursor;
  }
  return { items, truncated: true };
}
