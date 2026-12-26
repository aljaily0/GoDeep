/**
 * Pure logic of the AI Assistant panel (ASK / PLAN / ACT). No React, no fetch.
 * The assistant only calls endpoints that already exist; the backend stays the authority for permissions, the egress
 * firewall, the AI gateway, the emergency stop and approvals. Nothing here decides that something is allowed.
 */
import { draftKey, denialReasons, validateQueryInput } from "../_lib/ai-governance-logic";
import type { PreparedQuery, QueryDraft, QueryResult } from "../_lib/ai-governance-logic";
import { companyPath, orgPath } from "../_lib/api-client";
import { newRequestBody, validateNewRequest } from "../_lib/engineering-logic";

// ------------------------------------------------------------------------------------------------------ availability
export const MODES = ["ask", "plan", "act"] as const;
export type Mode = (typeof MODES)[number];
export const ACT_KINDS = ["task", "engineering", "batch"] as const;
export type ActKind = (typeof ACT_KINDS)[number];
export type Capability = "ask" | "plan" | ActKind;

/** Exactly what the backend route of each capability requires (engineering requests check two permissions). */
export const REQUIRED: Record<Capability, readonly string[]> = {
  ask: ["tasks.update"],
  plan: ["tasks.create"],
  task: ["tasks.create"],
  engineering: ["tasks.create", "software.read"],
  batch: ["tasks.manage"],
};

export type PermStatus = "loading" | "ready" | "error";
export interface Availability { state: "checking" | "unverified" | "denied" | "ok"; missing: string[] }

/** Fails closed: nothing is "ok" until the permissions of the current organisation have been loaded. */
export function availability(cap: Capability, permStatus: PermStatus, can: (p: string) => boolean): Availability {
  if (permStatus === "loading") return { state: "checking", missing: [] };
  if (permStatus === "error") return { state: "unverified", missing: [...REQUIRED[cap]] };
  const missing = REQUIRED[cap].filter((p) => !can(p));
  return { state: missing.length ? "denied" : "ok", missing };
}

// ------------------------------------------------------------------------------------------------------ problems
export type ProblemKind = "denied" | "stopped" | "unavailable" | "budget" | "rate" | "forbidden" | "invalid" | "conflict" | "notfound" | "network" | "error";
/** Refusals of the content itself: the same text must not be sent again. */
const CONTENT_BLOCKS = new Set(["egress_denied", "ai_not_authorized", "prompt_injection_detected"]);
const STOP_CODES = new Set(["kill_switch_active", "kill_switch_unavailable"]);
const BUDGET_CODES = new Set(["budget_exceeded", "cost_unverifiable", "session_budget_exceeded"]);
const OFF_CODES = new Set(["external_egress_disabled", "external_ai_disabled", "local_inference_unavailable", "engineering_agent_disabled"]);
export const isContentBlock = (code?: string | null) => !!code && CONTENT_BLOCKS.has(code);

export function classifyProblem(status: number, code?: string | null): ProblemKind {
  if (status === 0) return "network";
  if (code && STOP_CODES.has(code)) return "stopped";
  if (isContentBlock(code) || code === "confirmation_invalid") return "denied";
  if (code && BUDGET_CODES.has(code)) return "budget";
  if (status === 429) return "rate";
  if (status === 501 || status === 503 || (code && OFF_CODES.has(code))) return "unavailable";
  if (status === 403) return "forbidden";
  if (status === 400 || status === 422) return "invalid";
  if (status === 409) return "conflict";
  if (status === 404) return "notfound";
  return "error";
}

export interface ProblemLike {
  status: number; code?: string; detail?: string; title?: string; correlationId?: string;
  reasons?: string[]; errors?: { loc?: string[]; msg: string }[];
}
export interface ProblemView { kind: ProblemKind; code: string | null; detail: string; reasons: string[]; correlationId: string | null }
/** The server's own words and reason codes, unchanged; nothing is invented. */
export function describeProblem(e: ProblemLike): ProblemView {
  return { kind: classifyProblem(e.status, e.code), code: e.code ?? null, detail: e.detail || e.title || `HTTP ${e.status}`,
    reasons: denialReasons(e), correlationId: e.correlationId ?? null };
}

// ------------------------------------------------------------------------------------------------------ ASK (prepare -> confirm)
export type AskState =
  | { step: "edit"; blocked: string | null }
  | { step: "preparing"; blocked: string | null; draft: QueryDraft }
  | { step: "prepared"; blocked: string | null; draft: QueryDraft; prep: PreparedQuery }
  | { step: "sending"; blocked: string | null; draft: QueryDraft }
  | { step: "answered"; blocked: string | null; result: QueryResult };
export type AskEvent =
  | { type: "edit" }
  | { type: "prepare"; draft: QueryDraft }
  | { type: "prepared"; prep: PreparedQuery }
  | { type: "send" }
  | { type: "answered"; result: QueryResult }
  | { type: "failed"; code?: string };
export const ASK_IDLE: AskState = { step: "edit", blocked: null };

export function canPrepare(s: AskState, draft: QueryDraft): boolean {
  return s.step !== "preparing" && s.step !== "sending" && validateQueryInput(draft.category, draft.query).length === 0 && s.blocked !== draftKey(draft);
}

export function askReducer(s: AskState, ev: AskEvent): AskState {
  switch (ev.type) {
    case "edit": return s.step === "preparing" || s.step === "sending" ? s : { step: "edit", blocked: s.blocked };
    case "prepare": return canPrepare(s, ev.draft) ? { step: "preparing", blocked: s.blocked, draft: ev.draft } : s;
    case "prepared": return s.step === "preparing" ? { step: "prepared", blocked: s.blocked, draft: s.draft, prep: ev.prep } : s;
    // the confirmation id is single use: it is dropped as soon as it is sent
    case "send": return s.step === "prepared" ? { step: "sending", blocked: s.blocked, draft: s.draft } : s;
    case "answered": return s.step === "sending" ? { step: "answered", blocked: s.blocked, result: ev.result } : s;
    case "failed": {
      if (s.step !== "preparing" && s.step !== "sending") return s;
      return { step: "edit", blocked: isContentBlock(ev.code) ? draftKey(s.draft) : s.blocked };
    }
  }
}

// ------------------------------------------------------------------------------------------------------ PLAN (read-only preview)
export const GOAL_MIN = 5;
export const GOAL_MAX = 3000;
export const validGoal = (g: string) => { const n = g.trim().length; return n >= GOAL_MIN && g.length <= GOAL_MAX; };
export const planPreviewRequest = (orgId: number, goal: string) => ({ path: companyPath(orgId, "/ai-ceo/plans/preview"), body: { goal: goal.trim() } });

export interface PlanTask { title: string; description?: string; priority: string }
export interface PlanPreviewResponse {
  goal: string; source: string; fallback_reason?: string | null; ai_request_id?: string | null; requires_approval?: boolean; tasks?: PlanTask[];
  safety?: { read_only?: boolean; tasks_created?: number; actions_executed?: number };
}
export interface PlanView {
  goal: string; tasks: PlanTask[]; source: string; modelUsed: boolean; fallbackReason: string | null; requestId: string | null;
  tasksCreated: number | null; actionsExecuted: number | null;
}
export function mapPlanPreview(r: PlanPreviewResponse): PlanView {
  return {
    goal: r.goal, tasks: r.tasks ?? [], source: r.source, modelUsed: r.source !== "local_fallback",
    fallbackReason: r.fallback_reason ?? null, requestId: r.ai_request_id ?? null,
    tasksCreated: r.safety?.tasks_created ?? null, actionsExecuted: r.safety?.actions_executed ?? null,
  };
}

// ------------------------------------------------------------------------------------------------------ ACT (edit -> review -> send)
export const PRIORITIES = ["low", "medium", "high", "urgent"] as const;
export interface TaskDraft { title: string; description: string; priority: string }
export interface EngineeringDraft { repositoryId: string; title: string; text: string }
export interface ActRequest { kind: ActKind; path: string; body: Record<string, unknown>; /** an Idempotency-Key is honoured by the route */ idempotent: boolean }

export function buildTaskRequest(orgId: number, d: TaskDraft): ActRequest | null {
  const title = d.title.trim();
  if (title.length < 2 || title.length > 240 || d.description.length > 10000 || !(PRIORITIES as readonly string[]).includes(d.priority)) return null;
  return { kind: "task", path: orgPath(orgId, "/tasks"), body: { title, description: d.description, priority: d.priority }, idempotent: true };
}
export function buildEngineeringRequest(orgId: number, d: EngineeringDraft): ActRequest | null {
  if (validateNewRequest(d).length > 0) return null;
  return { kind: "engineering", path: orgPath(orgId, "/engineering/requests"), body: newRequestBody(d), idempotent: true };
}
/** planning/generate WRITES pending tasks and has no Idempotency-Key, so it is an action, never a "preview". */
export function buildBatchRequest(orgId: number, goal: string): ActRequest | null {
  return validGoal(goal) ? { kind: "batch", path: companyPath(orgId, "/planning/generate"), body: { goal: goal.trim() }, idempotent: false } : null;
}

export interface ActOutcome { kind: ActKind; href: string; taskId: number | null; status: string | null; count: number; source: string | null; fallbackReason: string | null }
export function mapActOutcome(kind: ActKind, response: unknown): ActOutcome {
  const r = (response ?? {}) as { id?: number; status?: string; task_id?: number; tasks?: unknown[]; source?: string; fallback_reason?: string | null };
  const base: ActOutcome = { kind, href: "/enterprise/approvals", taskId: null, status: null, count: 1, source: null, fallbackReason: null };
  if (kind === "task") return { ...base, taskId: r.id ?? null, status: r.status ?? null };
  if (kind === "engineering") return { ...base, taskId: r.task_id ?? null, href: typeof r.task_id === "number" ? `/enterprise/engineering/${r.task_id}` : "/enterprise/engineering" };
  return { ...base, count: r.tasks?.length ?? 0, source: r.source ?? null, fallbackReason: r.fallback_reason ?? null };
}

export type ActState =
  | { step: "edit"; checkBeforeRetry: boolean }
  | { step: "review"; request: ActRequest }
  | { step: "sending"; request: ActRequest }
  | { step: "done"; outcome: ActOutcome };
export type ActEvent =
  | { type: "review"; request: ActRequest | null }
  | { type: "edit" }
  | { type: "send" }
  | { type: "succeeded"; response: unknown }
  | { type: "failed"; kind: ProblemKind };
export const ACT_IDLE: ActState = { step: "edit", checkBeforeRetry: false };

export function actReducer(s: ActState, ev: ActEvent): ActState {
  switch (ev.type) {
    case "review": return s.step === "edit" && ev.request ? { step: "review", request: ev.request } : s;
    case "edit": return s.step === "sending" ? s : ACT_IDLE;
    case "send": return s.step === "review" ? { step: "sending", request: s.request } : s;   // only a reviewed request is sent
    case "succeeded": return s.step === "sending" ? { step: "done", outcome: mapActOutcome(s.request.kind, ev.response) } : s;
    case "failed": {
      if (s.step !== "sending") return s;
      // the outcome may be unknown after these; only an idempotent request may be offered again as it is
      const transient = ev.kind === "network" || ev.kind === "error" || ev.kind === "rate";
      if (transient && s.request.idempotent) return { step: "review", request: s.request };
      return { step: "edit", checkBeforeRetry: !s.request.idempotent && (ev.kind === "network" || ev.kind === "error") };
    }
  }
}

// ------------------------------------------------------------------------------------------------------ history (memory only)
export const HISTORY_CAP = 20;
export type HistoryOutcome = "answered" | "proposal" | "submitted" | "refused" | "failed";
export interface HistoryEntry { id: number; mode: Mode; label: string; outcome: HistoryOutcome }
/** Newest first, capped. The list lives in component state only and is lost when the panel closes. */
export function addHistory(list: HistoryEntry[], mode: Mode, label: string, outcome: HistoryOutcome): HistoryEntry[] {
  const text = label.trim().replace(/\s+/g, " ");
  const entry = { id: (list[0]?.id ?? 0) + 1, mode, label: text.length > 80 ? `${text.slice(0, 79)}\u2026` : text, outcome };
  return [entry, ...list].slice(0, HISTORY_CAP);
}
export const problemOutcome = (kind: ProblemKind): HistoryOutcome => (kind === "denied" || kind === "forbidden" || kind === "stopped" || kind === "budget" ? "refused" : "failed");
