/**
 * Pure logic of the AI Governance centre (contract: docs/01-architecture/ai-architecture/AI_GOVERNANCE_API.md, v1 frozen).
 * The backend is the only authority: this module maps what it returns to display metadata, mirrors the server validation of the
 * egress policy as a CONVENIENCE (the server re-validates everything and its errors are shown), builds request payloads and
 * classifies problems. It never decides whether something is allowed.
 */
import type { Query } from "./api-client";

export type Tone = "neutral" | "success" | "warning" | "error" | "info" | "accent";

// ------------------------------------------------------------------------------------------------------ types (contract section 3)
export interface ProviderHealth { state: string; consecutive_failures?: number | null; retry_at?: string | null; detail?: string | null }
export interface ModelApproval { status?: string | null; decided_by?: number | null; decided_at?: string | null }
export interface ModelPricing { currency?: string | null; input_per_mtok?: number | string | null; output_per_mtok?: number | string | null; cached_input_per_mtok?: number | string | null }
export interface AiModel {
  model_id: string; model_version?: string | null; location?: string | null; capabilities?: string[]; context_window?: number | null;
  max_output_tokens?: number | null; quality_tier?: string | null; data_handling?: Record<string, string>; pricing?: ModelPricing | null;
  approval?: ModelApproval | null;
}
export interface ProviderScopeState { state?: string | null }
/** `global` = Platform Operator switch (read-only here), `tenant` = this organization's switch; routing needs BOTH enabled. */
export interface AiProvider { provider_id: string; location?: string | null; health?: ProviderHealth | null; models?: AiModel[]; global?: ProviderScopeState | null; tenant?: ProviderScopeState | null; effective_state?: string | null }
export interface ProvidersResponse { organization_id?: number; providers: AiProvider[]; external_egress_enabled?: boolean; note?: string }

export interface SourceEntry { kind: string; host: string; path_prefixes: string[]; ports?: number[]; license_hint?: string | null }
export interface EgressPolicy {
  enabled: boolean; allowed_categories: string[]; max_query_chars: number; allowed_providers: string[]; allowed_url_hosts: string[];
  private_terms: string[]; retrieval_enabled: boolean; retrieval_sources: SourceEntry[];
  version?: number | null; updated_by?: number | null; updated_at?: string | null;
}
export interface EgressAuditRecord {
  id: string | number; kind: string; request_id?: string | null; decision: string; category?: string | null; normalized_query?: string | null;
  query_sha256?: string | null; query_chars?: number | null; reasons?: string[] | null; detections?: string[] | null; provider?: string | null;
  host?: string | null; url?: string | null; final_url?: string | null; resolved_ip?: string | null; content_sha256?: string | null;
  license?: unknown; policy_version?: number | null; actor_user_id?: number | null; created_at: string | null;
}

// ------------------------------------------------------------------------------------------------------ provider health
export const HEALTH_STATES = ["AVAILABLE", "DEGRADED", "RATE_LIMITED", "UNAVAILABLE", "DISABLED", "CONFIGURATION_ERROR"] as const;
export type HealthState = (typeof HEALTH_STATES)[number];
const HEALTH_TONE: Record<HealthState, Tone> = {
  AVAILABLE: "success", DEGRADED: "warning", RATE_LIMITED: "warning", UNAVAILABLE: "error", DISABLED: "neutral", CONFIGURATION_ERROR: "error",
};
export function normalizeHealthState(state: unknown): HealthState | "UNKNOWN" {
  const s = typeof state === "string" ? state.trim().toUpperCase().replace(/[\s-]+/g, "_") : "";
  return (HEALTH_STATES as readonly string[]).includes(s) ? (s as HealthState) : "UNKNOWN";
}
export function healthTone(state: unknown): Tone {
  const s = normalizeHealthState(state);
  return s === "UNKNOWN" ? "neutral" : HEALTH_TONE[s];
}
export const healthLabelKey = (state: unknown) => `AIG_health_${normalizeHealthState(state)}`;
/** Only a provider the operator disabled (state DISABLED) can be enabled again; every other state can be disabled. Convenience only. */
export function providerToggle(state: unknown): "disable" | "enable" { return normalizeHealthState(state) === "DISABLED" ? "enable" : "disable"; }
/** The button on a provider card changes THIS tenant's switch only: it follows the tenant state, never the platform one. */
export function tenantToggle(p: Pick<AiProvider, "tenant">): "disable" | "enable" { return providerToggle(p.tenant?.state); }
/** True when a Platform Operator disabled the provider for everyone: a tenant enable cannot lift it (server-enforced; this is only a hint). */
export function globallyDisabled(p: Pick<AiProvider, "global">): boolean { return normalizeHealthState(p.global?.state) === "DISABLED"; }
export const REASON_MIN = 3;
export const REASON_MAX = 500;
export const validReason = (r: string) => r.trim().length >= REASON_MIN && r.length <= REASON_MAX;
export const providerSwitchBody = (reason: string) => ({ reason: reason.trim() });

export type LocationKind = "local" | "external" | "mixed" | "unknown";
/** Location of a provider: its own field when the server sends one, else derived from its models. */
export function providerLocation(p: Pick<AiProvider, "location" | "models">): LocationKind {
  const own = (p.location ?? "").toLowerCase();
  if (own === "local" || own === "external") return own;
  const locs = new Set((p.models ?? []).map((m) => (m.location ?? "").toLowerCase()).filter(Boolean));
  if (locs.size === 0) return "unknown";
  if (locs.size > 1) return "mixed";
  const only = [...locs][0];
  return only === "local" || only === "external" ? only : "unknown";
}
export const locationLabelKey = (l: LocationKind) => `AIG_loc_${l}`;
export const locationTone = (l: LocationKind): Tone => (l === "local" ? "success" : l === "external" ? "warning" : l === "mixed" ? "info" : "neutral");

/** Seconds until `retry_at` (never negative); null when absent or unparsable. */
export function retryInSeconds(retryAt: string | null | undefined, nowMs: number): number | null {
  if (!retryAt) return null;
  const t = new Date(retryAt).getTime();
  return Number.isNaN(t) ? null : Math.max(0, Math.round((t - nowMs) / 1000));
}

// ------------------------------------------------------------------------------------------------------ model approval
export type ApprovalKind = "approved" | "disabled" | "not_approved";
export function approvalKind(m: Pick<AiModel, "approval">): ApprovalKind {
  const s = (m.approval?.status ?? "").toLowerCase();
  return s === "approved" ? "approved" : s === "disabled" ? "disabled" : "not_approved";
}
export const approvalTone = (k: ApprovalKind): Tone => (k === "approved" ? "success" : k === "disabled" ? "error" : "warning");
export const approvalLabelKey = (k: ApprovalKind) => `AIG_appr_${k}`;
/** Convenience: which model actions make sense for the shown state (the server decides). */
export function modelActions(k: ApprovalKind): ("approve" | "disable")[] { return k === "approved" ? ["disable"] : k === "disabled" ? ["approve"] : ["approve", "disable"]; }
export function modelActionBody(providerId: string, modelId: string, note: string): { provider_id: string; model_id: string; note: string } {
  return { provider_id: providerId, model_id: modelId, note: note.trim() };
}

/** "1.2k" / "128k" / "1M" style token counts; "-" when unknown. Digits only (LTR-safe). */
export function formatTokens(n: number | null | undefined): string {
  if (n === null || n === undefined || !Number.isFinite(n) || n < 0) return "\u2014";
  if (n >= 1_000_000) return `${+(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1000) return `${+(n / 1000).toFixed(1)}k`;
  return String(n);
}
/** "in 3 / out 15 USD per 1M tokens"; null when the server sent no pricing. */
export function formatPricing(p: ModelPricing | null | undefined): { input: string; output: string; cached: string | null; currency: string } | null {
  if (!p) return null;
  const f = (v: number | string | null | undefined) => (v === null || v === undefined || v === "" ? null : String(v));
  const input = f(p.input_per_mtok), output = f(p.output_per_mtok);
  if (input === null && output === null) return null;
  return { input: input ?? "\u2014", output: output ?? "\u2014", cached: f(p.cached_input_per_mtok), currency: p.currency ?? "" };
}

// ------------------------------------------------------------------------------------------------------ egress policy editor
export const POLICY_CATEGORIES = ["official_docs", "best_practices", "public_examples", "package_lookup", "standards"] as const;
export const SOURCE_KINDS = ["docs", "registry", "repository", "standard"] as const;
export const MAX_QUERY_MIN = 20;
export const MAX_QUERY_MAX = 400;
export const MAX_QUERY_DEFAULT = 200;

export interface SourceDraft { kind: string; host: string; prefixes: string; ports?: string; licenseHint?: string }
/** Backend SourceIn: at most 10 ports (1..65535; 443 is always implied), license_hint at most 60 characters or null. */
export const MAX_SOURCE_PORTS = 10;
export const LICENSE_HINT_MAX = 60;
export interface PolicyDraft {
  enabled: boolean; categories: string[]; maxQueryChars: string; providers: string[]; urlHosts: string; privateTerms: string;
  retrievalEnabled: boolean; sources: SourceDraft[];
}
export const EMPTY_DRAFT: PolicyDraft = {
  enabled: false, categories: [], maxQueryChars: String(MAX_QUERY_DEFAULT), providers: [], urlHosts: "", privateTerms: "", retrievalEnabled: false, sources: [],
};

/** GET /ai-egress-policy answers `{organization_id, policy: {...}, external_egress_enabled, ...}`; accept a bare policy too. */
export function unwrapPolicyResponse(r: unknown): EgressPolicy | null {
  if (!r || typeof r !== "object") return null;
  const o = r as { policy?: unknown };
  return (o.policy && typeof o.policy === "object" ? o.policy : r) as EgressPolicy;
}
/** PUT body: the editable fields plus the version the edit was based on (optimistic concurrency: 409 on a lost update). */
export function buildPolicyPut(d: PolicyDraft, base: EgressPolicy | null | undefined) {
  return { ...buildPolicyPayload(d), expected_version: typeof base?.version === "number" ? base.version : 0 };
}

/** Server values -> editable text fields (lists become one entry per line). */
export function draftFromPolicy(p: EgressPolicy | null | undefined): PolicyDraft {
  if (!p) return { ...EMPTY_DRAFT, categories: [], providers: [], sources: [] };
  return {
    enabled: !!p.enabled, categories: [...(p.allowed_categories ?? [])], maxQueryChars: String(p.max_query_chars ?? MAX_QUERY_DEFAULT),
    providers: [...(p.allowed_providers ?? [])], urlHosts: (p.allowed_url_hosts ?? []).join("\n"), privateTerms: (p.private_terms ?? []).join("\n"),
    retrievalEnabled: !!p.retrieval_enabled,
    sources: (p.retrieval_sources ?? []).map((s) => ({
      kind: s.kind, host: s.host, prefixes: (s.path_prefixes ?? []).join("\n"), ports: (s.ports ?? []).join(", "), licenseHint: s.license_hint ?? "",
    })),
  };
}

/** Split on newlines, commas, semicolons and whitespace-only separators; trims and drops empties. */
export function splitList(text: string): string[] {
  return text.split(/[\n\r,;]+/).map((x) => x.trim()).filter((x) => x.length > 0);
}
/** Lowercase, strip scheme, credentials, port-less path, query/fragment and trailing dot: `HTTPS://Docs.Python.org/3/` -> `docs.python.org`. */
export function normalizeHost(raw: string): string {
  let h = raw.trim().toLowerCase();
  h = h.replace(/^[a-z][a-z0-9+.-]*:\/\//, "");
  h = h.replace(/[/?#].*$/, "");
  h = h.replace(/^[^@]*@/, "");
  return h.replace(/\.$/, "");
}
export function normalizeHosts(text: string): string[] {
  const out: string[] = [];
  for (const raw of splitList(text)) { const h = normalizeHost(raw); if (h && !out.includes(h)) out.push(h); }
  return out;
}
const HOST_RE = /^(\*\.)?[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$/;
const IPV4_RE = /^\d{1,3}(\.\d{1,3}){3}$/;
export function isValidHost(h: string, opts: { wildcard: boolean } = { wildcard: true }): boolean {
  if (!HOST_RE.test(h) || h.length > 253) return false;
  if (!opts.wildcard && h.startsWith("*.")) return false;
  return !IPV4_RE.test(h.replace(/^\*\./, ""));
}
/** Trimmed, case-insensitively de-duplicated (first spelling kept) private terms. */
export function normalizeTerms(text: string): string[] {
  const seen = new Set<string>(); const out: string[] = [];
  for (const t of splitList(text)) { const k = t.toLowerCase(); if (!seen.has(k)) { seen.add(k); out.push(t); } }
  return out;
}
export function normalizePrefixes(text: string): string[] {
  const out: string[] = [];
  for (const raw of splitList(text)) { const p = raw.startsWith("/") ? raw : `/${raw}`; if (!out.includes(p)) out.push(p); }
  return out;
}
/** Ports typed as a comma/newline separated list. A token that is not a number stays NaN so validation can reject it. */
export function parsePorts(text: string | undefined): number[] {
  const out: number[] = [];
  for (const raw of (text ?? "").split(/[\s,;]+/).filter(Boolean)) {
    const n = /^\d+$/.test(raw) ? Number(raw) : NaN;
    if (!out.includes(n)) out.push(n);
  }
  return out;
}
export const isValidPort = (n: number) => Number.isInteger(n) && n >= 1 && n <= 65535;
export const isValidPrefix = (p: string) => p.startsWith("/") && !p.includes("..") && !p.includes("\\") && !/\s/.test(p);

export type PolicyErrorCode = "category" | "maxQuery" | "urlHost" | "term" | "sourceKind" | "sourceHost" | "sourcePrefix" | "sourceDuplicate" | "sourcePort" | "sourcePortCount" | "sourceLicense" | "retrievalNoSources";
export interface PolicyError { code: PolicyErrorCode; index?: number; value?: string }
/** Mirror of the server rules, for early feedback only. An empty result never means the server will accept the policy. */
export function validatePolicy(d: PolicyDraft): PolicyError[] {
  const errs: PolicyError[] = [];
  for (const c of d.categories) if (!(POLICY_CATEGORIES as readonly string[]).includes(c)) errs.push({ code: "category", value: c });
  const n = Number(d.maxQueryChars);
  if (!/^\d+$/.test(d.maxQueryChars.trim()) || !Number.isInteger(n) || n < MAX_QUERY_MIN || n > MAX_QUERY_MAX) errs.push({ code: "maxQuery" });
  for (const h of normalizeHosts(d.urlHosts)) if (!isValidHost(h, { wildcard: false })) errs.push({ code: "urlHost", value: h });
  const seen = new Set<string>();
  d.sources.forEach((s, index) => {
    if (!(SOURCE_KINDS as readonly string[]).includes(s.kind)) errs.push({ code: "sourceKind", index, value: s.kind });
    const h = normalizeHost(s.host);
    if (!isValidHost(h)) errs.push({ code: "sourceHost", index, value: h });
    for (const p of normalizePrefixes(s.prefixes)) if (!isValidPrefix(p)) errs.push({ code: "sourcePrefix", index, value: p });
    const ports = parsePorts(s.ports);
    if (!ports.every(isValidPort)) errs.push({ code: "sourcePort", index, value: (s.ports ?? "").trim() });
    if (ports.length > MAX_SOURCE_PORTS) errs.push({ code: "sourcePortCount", index });
    if ((s.licenseHint ?? "").trim().length > LICENSE_HINT_MAX) errs.push({ code: "sourceLicense", index });
    const key = `${s.kind}|${h}`;
    if (seen.has(key)) errs.push({ code: "sourceDuplicate", index, value: h }); else seen.add(key);
  });
  if (d.retrievalEnabled && d.sources.length === 0) errs.push({ code: "retrievalNoSources" });
  return errs;
}
const GV_POLICY_ERRORS: readonly PolicyErrorCode[] = ["sourcePort", "sourcePortCount", "sourceLicense"];
export const policyErrorKey = (c: PolicyErrorCode) => `${GV_POLICY_ERRORS.includes(c) ? "GV_perr_" : "AIG_perr_"}${c}`;
export const errorsFor = (errs: PolicyError[], code: PolicyErrorCode, index?: number) => errs.filter((e) => e.code === code && (index === undefined || e.index === index));

/** PUT body: only the contract's policy fields, normalised. Version/updated_* are server-owned and never sent. */
export function buildPolicyPayload(d: PolicyDraft): Omit<EgressPolicy, "version" | "updated_by" | "updated_at"> {
  return {
    enabled: d.enabled,
    allowed_categories: POLICY_CATEGORIES.filter((c) => d.categories.includes(c)),
    max_query_chars: Number(d.maxQueryChars.trim()),
    allowed_providers: [...new Set(d.providers)],
    allowed_url_hosts: normalizeHosts(d.urlHosts),
    private_terms: normalizeTerms(d.privateTerms),
    retrieval_enabled: d.retrievalEnabled,
    retrieval_sources: d.sources.map((s) => ({
      kind: s.kind, host: normalizeHost(s.host), path_prefixes: normalizePrefixes(s.prefixes),
      ports: parsePorts(s.ports), license_hint: (s.licenseHint ?? "").trim() || null,
    })),
  };
}
/** True when the draft differs from the server policy once both are normalised. */
export function isDirty(d: PolicyDraft, server: EgressPolicy | null | undefined): boolean {
  const a = JSON.stringify(buildPolicyPayload(d));
  const sd = draftFromPolicy(server);
  return a !== JSON.stringify(buildPolicyPayload(sd));
}
export function toggleIn(list: string[], value: string, on: boolean): string[] {
  const has = list.includes(value);
  return on ? (has ? list : [...list, value]) : list.filter((x) => x !== value);
}

// ------------------------------------------------------------------------------------------------------ audit viewer
export const AUDIT_KINDS = ["query", "retrieval"] as const;
export const AUDIT_DECISIONS = ["allowed", "denied"] as const;
export const AUDIT_PAGE = 25;
export interface AuditFilters { kind: string; decision: string }
export const NO_AUDIT_FILTERS: AuditFilters = { kind: "", decision: "" };
/** Only known filter values are sent; empty values are omitted (the client drops them). */
export function auditQuery(f: AuditFilters, cursor: string | null, limit = AUDIT_PAGE): Query {
  return {
    limit,
    cursor: cursor ?? undefined,
    kind: (AUDIT_KINDS as readonly string[]).includes(f.kind) ? f.kind : undefined,
    decision: (AUDIT_DECISIONS as readonly string[]).includes(f.decision) ? f.decision : undefined,
  };
}
export function auditQueryString(f: AuditFilters, cursor: string | null, limit = AUDIT_PAGE): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(auditQuery(f, cursor, limit))) if (v !== undefined && v !== null && v !== "") p.set(k, String(v));
  const s = p.toString();
  return s ? `?${s}` : "";
}
export const activeAuditFilters = (f: AuditFilters) => (f.kind ? 1 : 0) + (f.decision ? 1 : 0);
export function decisionTone(decision: string | null | undefined): Tone {
  const d = (decision ?? "").toLowerCase();
  return d === "allowed" || d === "allow" ? "success" : d === "denied" || d === "deny" || d === "rejected" ? "error" : d === "review" ? "warning" : "neutral";
}
export const decisionLabelKey = (decision: string | null | undefined) => {
  const d = (decision ?? "").toLowerCase();
  return d === "allowed" || d === "denied" ? `AIG_dec_${d}` : "AIG_dec_other";
};
export const kindLabelKey = (kind: string | null | undefined) => (kind === "query" || kind === "retrieval" ? `AIG_kind_${kind}` : "AIG_kind_other");
/** Where the record went: provider for a query, host (or URL) for a retrieval; null when the server stored neither. */
export function auditTarget(r: Pick<EgressAuditRecord, "kind" | "provider" | "host" | "url">): string | null {
  return (r.kind === "retrieval" ? r.host || r.url : r.provider || r.host) || null;
}
/** First 12 characters of a hash for table cells (the full value is in the drawer). */
export const shortHash = (h: string | null | undefined) => (h ? h.slice(0, 12) : "");
export function licenseSummary(lic: unknown): string | null {
  if (!lic || typeof lic !== "object") return null;
  const l = lic as { spdx_ids?: unknown; incorporation?: unknown; reference?: unknown };
  const ids = Array.isArray(l.spdx_ids) ? l.spdx_ids.map(String).join(", ") : "";
  const parts = [ids, typeof l.reference === "string" ? `ref:${l.reference}` : "", typeof l.incorporation === "string" ? `code:${l.incorporation}` : ""].filter(Boolean);
  return parts.length ? parts.join(" | ") : null;
}

// ------------------------------------------------------------------------------------------------------ problems
export type GovProblem = "denied" | "unavailable" | "forbidden" | "invalid" | "conflict" | "notfound" | "network" | "error";
const UNAVAILABLE_CODES = new Set(["external_egress_disabled", "local_inference_unavailable", "kill_switch_active"]);
const DENIED_CODES = new Set(["egress_denied", "retrieval_denied", "confirmation_invalid"]);
/**
 * 403 egress_denied / retrieval_denied is a firewall DENIAL (not a permission problem); other 403 = forbidden; 501/503 and the
 * *_disabled/unavailable codes = unavailable; 422/400 = invalid input. None of these is ever shown as success.
 */
export function classifyGovProblem(status: number, code?: string | null): GovProblem {
  if (status === 0) return "network";
  if (status === 403 && code && DENIED_CODES.has(code)) return "denied";
  if (status === 501 || status === 503 || (code && UNAVAILABLE_CODES.has(code))) return "unavailable";
  if (status === 403) return "forbidden";
  if (status === 422 || status === 400) return "invalid";
  if (status === 409) return "conflict";
  if (status === 404) return "notfound";
  return "error";
}
/** Stable denial reason codes from a problem (`reasons` extension member, then `errors[].msg`). Never invents a reason. */
export function denialReasons(err: { reasons?: string[] | null; errors?: { loc?: string[]; msg: string }[] | null } | null | undefined): string[] {
  const out: string[] = [];
  for (const r of err?.reasons ?? []) if (r && !out.includes(r)) out.push(r);
  for (const e of err?.errors ?? []) if (e?.msg && !out.includes(e.msg)) out.push(e.msg);
  return out;
}
/** Server field errors keyed by their last `loc` segment, so the editor can show each next to its control. */
export function fieldErrorMap(err: { errors?: { loc?: string[]; msg: string }[] | null } | null | undefined): Record<string, string[]> {
  const m: Record<string, string[]> = {};
  for (const e of err?.errors ?? []) {
    const loc = (e.loc ?? []).filter((x) => x !== "body");
    const key = String(loc[0] ?? "_");
    (m[key] ??= []).push(e.msg);
  }
  return m;
}
/** Known stable reason / detection codes that have a translation; everything else renders as the raw code. */
export const KNOWN_REASONS = [
  "egress_disabled", "query_not_text", "classification_not_public", "category_not_allowed", "provider_not_egress_approved",
  "empty_query", "query_too_long", "too_many_lines", "sensitive_content_detected", "not_canonical", "not_approved", "approval_error",
  "outbound_structure", "outbound_tools", "outbound_schema", "outbound_correlation_id",
] as const;
export function reasonLabel(t: (k: string) => string, code: string): string {
  if (!(KNOWN_REASONS as readonly string[]).includes(code)) return code;
  const k = `AIG_reason_${code}`;
  const v = t(k);
  return v === k ? code : v;
}

// ------------------------------------------------------------------------------------------------------ public knowledge tester
export const RETRIEVE_PURPOSES = ["documentation", "code_reference"] as const;
export const ANSWER_MAX_QUERY = MAX_QUERY_MAX;
export function validateQueryInput(category: string, query: string): ("category" | "query")[] {
  const errs: ("category" | "query")[] = [];
  if (!(POLICY_CATEGORIES as readonly string[]).includes(category)) errs.push("category");
  if (query.trim().length === 0 || query.length > ANSWER_MAX_QUERY) errs.push("query");
  return errs;
}
export function validateRetrieveInput(url: string, purpose: string): ("url" | "purpose")[] {
  const errs: ("url" | "purpose")[] = [];
  let ok = false;
  try { const u = new URL(url.trim()); ok = u.protocol === "https:" || u.protocol === "http:"; } catch { ok = false; }
  if (!ok) errs.push("url");
  if (!(RETRIEVE_PURPOSES as readonly string[]).includes(purpose)) errs.push("purpose");
  return errs;
}
export const queryBody = (category: string, query: string) => ({ category, query: query.trim() });
export const retrieveBody = (url: string, purpose: string) => ({ url: url.trim(), purpose });

/** Step 1 result: nothing has been transmitted. The user must confirm THIS exact query and destination. */
export interface PreparedQuery {
  decision: string; transmitted: boolean; confirmation_id: string; expires_at: string; ttl_seconds?: number; outbound_query: string; category?: string | null;
  destination: { provider: string; model: string; location?: string | null; host?: string | null }; leaves_local_environment: boolean; notice?: string;
}
export interface QueryDraft { category: string; query: string }
export const draftKey = (d: QueryDraft) => JSON.stringify(queryBody(d.category, d.query));
/** The confirmation is bound to the prepared draft: ANY edit of category or query (or an expired id) invalidates it. */
export function confirmationUsable(prep: PreparedQuery | null, prepared: QueryDraft | null, draft: QueryDraft, nowMs: number): boolean {
  if (!prep || !prepared || draftKey(prepared) !== draftKey(draft)) return false;
  const exp = Date.parse(prep.expires_at);
  return Number.isFinite(exp) && nowMs < exp;
}
export const confirmSecondsLeft = (prep: PreparedQuery | null, nowMs: number): number | null => {
  if (!prep) return null;
  const exp = Date.parse(prep.expires_at);
  return Number.isFinite(exp) ? Math.max(0, Math.ceil((exp - nowMs) / 1000)) : null;
};
/** Body of the confirm call: exactly what the server showed (outbound query, provider, model), never the raw input. */
export const confirmBody = (prep: PreparedQuery) => ({ confirmation_id: prep.confirmation_id, query: prep.outbound_query, provider: prep.destination.provider, model: prep.destination.model });

export interface QueryResult { decision: string; normalized_query?: string | null; answer?: string | null; untrusted?: boolean; findings?: unknown[]; provider?: string | null; model?: string | null }
export interface CodeBlock { language?: string | null; sha256?: string | null; content?: string | null; text?: string | null; untrusted?: boolean; executable?: boolean }
export interface RetrieveResult {
  requested_url?: string; final_url?: string; redirects?: string[]; resolved_ip?: string; tls_verified?: boolean; retrieved_at?: string;
  content_type?: string; size?: number; sha256?: string; source_kind?: string; purpose?: string;
  license?: { spdx_ids?: string[]; source?: string; incorporation?: string; reference?: string; reasons?: string[] } | null;
  injection_findings?: unknown[]; injection_flagged?: boolean; secret_findings?: unknown[]; text?: string | null; code_blocks?: CodeBlock[];
  trust?: string; executable?: boolean; provenance?: Record<string, unknown> | null;
}
/** Findings may be plain codes or objects ({code|kind|type, message}); render them as text without inventing content. */
export function findingText(f: unknown): string {
  if (typeof f === "string") return f;
  if (f && typeof f === "object") {
    const o = f as Record<string, unknown>;
    const head = [o.code, o.kind, o.type, o.name].find((x) => typeof x === "string") as string | undefined;
    const msg = typeof o.message === "string" ? o.message : typeof o.detail === "string" ? o.detail : "";
    return [head, msg].filter(Boolean).join(": ") || JSON.stringify(o);
  }
  return String(f);
}
/** Anything the server marks as less than clean is surfaced; the UI always labels the result UNTRUSTED regardless. */
export function resultHasWarnings(r: RetrieveResult): boolean {
  return !!r.injection_flagged || (r.injection_findings?.length ?? 0) > 0 || (r.secret_findings?.length ?? 0) > 0;
}
export function licenseDecisionTone(d: string | null | undefined): Tone {
  const v = (d ?? "").toLowerCase();
  return v === "allow" || v === "allowed" ? "success" : v === "review" ? "warning" : v === "reject" || v === "rejected" || v === "deny" ? "error" : "neutral";
}
/** Code blocks are shown as inert text only. Their content field is `content` or `text` depending on the server build. */
export const codeBlockText = (b: CodeBlock): string => (typeof b.content === "string" ? b.content : typeof b.text === "string" ? b.text : "");

// ------------------------------------------------------------------------------------------------------ console posture
/**
 * What the console states about external egress. It mirrors the server's own rule (platform switch AND the organization
 * policy); anything not reported by the server is "unknown", never "open".
 */
export type Posture = "blocked_platform" | "blocked_policy" | "enabled" | "unknown";
export function egressPosture(platformOn: boolean | undefined, orgOn: boolean | undefined): Posture {
  if (platformOn === false) return "blocked_platform";
  if (orgOn === false) return "blocked_policy";
  return platformOn === true && orgOn === true ? "enabled" : "unknown";
}
export const postureTone = (p: Posture): Tone => (p === "enabled" ? "warning" : p === "unknown" ? "neutral" : "success");

/** GET /ai-egress-policy: the policy plus the platform master switch. */
export function egressView(body: unknown): { policy: EgressPolicy | null; platformOn: boolean | undefined } {
  const b = (body && typeof body === "object" ? body : {}) as { external_egress_enabled?: unknown };
  return { policy: unwrapPolicyResponse(body), platformOn: typeof b.external_egress_enabled === "boolean" ? b.external_egress_enabled : undefined };
}

// ------------------------------------------------------------------------------------------------------ AI policy (read-only view)
export interface AiPolicyView {
  configured: boolean; version: number; updatedAt: string | null; externalEnabled: boolean; maxClassification: string | null;
  providers: string[]; purposes: string[]; redactPii: boolean | undefined; blockInjection: boolean | undefined; budgets: { key: string; value: number }[];
}
const strings = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);
/** GET /ai-policy. Returns null when the body is not a policy (the UI then states it cannot show one). */
export function parseAiPolicy(body: unknown): AiPolicyView | null {
  if (!body || typeof body !== "object") return null;
  const b = body as Record<string, unknown>;
  if (!b.policy || typeof b.policy !== "object") return null;
  const p = b.policy as Record<string, unknown>;
  if (typeof p.external_enabled !== "boolean") return null;
  const budgets = p.budgets && typeof p.budgets === "object" ? Object.entries(p.budgets as Record<string, unknown>) : [];
  return {
    configured: b.configured === true, version: typeof b.version === "number" ? b.version : 0,
    updatedAt: typeof b.updated_at === "string" ? b.updated_at : null, externalEnabled: p.external_enabled,
    maxClassification: typeof p.max_external_classification === "string" ? p.max_external_classification : null,
    providers: strings(p.allowed_providers), purposes: strings(p.allowed_purposes),
    redactPii: typeof p.redact_pii_external === "boolean" ? p.redact_pii_external : undefined,
    blockInjection: typeof p.block_on_injection === "boolean" ? p.block_on_injection : undefined,
    budgets: budgets.filter((e): e is [string, number] => typeof e[1] === "number").map(([key, value]) => ({ key, value })),
  };
}

// ------------------------------------------------------------------------------------------------------ usage (read-only view)
export interface UsageTotal {
  period: string; provider: string; model: string; purpose: string; requests: number; succeeded: number; denied: number; failed: number;
  input_tokens: number; output_tokens: number; cost_estimated: number;
}
export interface UsageView { totals: UsageTotal[]; requests: number; denied: number; failed: number; tokens: number; cost: number }
/** GET /ai-usage `totals` (server-side aggregates, metadata only). Null when the body has no totals list. */
export function parseUsage(body: unknown): UsageView | null {
  const list = (body as { totals?: unknown } | null)?.totals;
  if (!Array.isArray(list)) return null;
  const num = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? v : 0);
  const str = (v: unknown) => (typeof v === "string" ? v : "");
  const totals = list.filter((x): x is Record<string, unknown> => !!x && typeof x === "object").map((x) => ({
    period: str(x.period), provider: str(x.provider), model: str(x.model), purpose: str(x.purpose), requests: num(x.requests),
    succeeded: num(x.succeeded), denied: num(x.denied), failed: num(x.failed), input_tokens: num(x.input_tokens),
    output_tokens: num(x.output_tokens), cost_estimated: num(x.cost_estimated),
  }));
  const sum = (f: (t: UsageTotal) => number) => totals.reduce((a, t) => a + f(t), 0);
  return { totals, requests: sum((t) => t.requests), denied: sum((t) => t.denied), failed: sum((t) => t.failed), tokens: sum((t) => t.input_tokens + t.output_tokens), cost: sum((t) => t.cost_estimated) };
}
