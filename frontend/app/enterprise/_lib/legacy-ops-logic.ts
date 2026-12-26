/**
 * Pure logic for the classic operations workspace on "/" (legacy task workbench, bulk actions, AI planning, agent console,
 * company records). No React, no I/O: unit-tested in node. Controls are gated by the server permissions of the current
 * company (`can`); they only decide what is shown, enabled or fetched - the backend enforces every action.
 */

export const LEGACY_STATUSES = ["pending", "approved", "rejected", "in_progress", "completed"] as const;
export const PRIORITIES = ["low", "medium", "high", "urgent"] as const;
export const SELECTABLE_STATUSES = ["approved", "in_progress"] as const;
export const TASK_PAGE_SIZE = 50;
export const BULK_BATCH = 20;

export interface LegacyTask {
  id: number; title: string; description: string; status: string; priority: string;
  created_by: number; assigned_to: number | null; due_at: string | null;
}
export interface TaskComment { id: number; full_name?: string; body?: string; created_at?: string | null }
export interface LegacyStats {
  tasks_total: number; tasks_pending: number; tasks_approved: number; tasks_rejected: number; agents_total: number;
  customers_total?: number; projects_total?: number; products_total?: number;
}

// ---------- permission gating ----------
export type Can = (permission: string) => boolean;
export const canCreateTask = (can: Can) => can("tasks.create");
/** planning/generate */
export const canPlan = (can: Can) => can("tasks.manage");
/** start, run-internal-*, execute-bulk, complete-after-review, agents/{id}/run */
export const canRun = (can: Can) => can("tasks.update");
/** GET /agent-executions (the classic run history) */
export const canListAgentRuns = (can: Can) => can("tasks.manage");
export const isSelectable = (status: string) => (SELECTABLE_STATUSES as readonly string[]).includes(status);
/**
 * Approve / reject: pending, tasks.approve, and not your own task unless you are the owner (the backend's self-review rule
 * additionally requires a one-member company and stays authoritative).
 */
export function canReviewTask(can: Can, role: string | null | undefined, t: Pick<LegacyTask, "status" | "created_by">, userId: number | null | undefined): boolean {
  return t.status === "pending" && (t.created_by !== userId || role === "owner") && can("tasks.approve");
}
export const canCompleteAfterReview = (can: Can, t: Pick<LegacyTask, "status">) => t.status === "in_progress" && canRun(can);

// ---------- selection ----------
export const startableIds = (tasks: LegacyTask[]) => tasks.filter((t) => isSelectable(t.status)).map((t) => t.id);
export function toggleId(selected: number[], id: number, on: boolean): number[] {
  const rest = selected.filter((x) => x !== id);
  return on ? [...rest, id] : rest;
}
/** Selection never contains ids that are no longer on screen. */
export const pruneSelection = (selected: number[], tasks: LegacyTask[]) => selected.filter((id) => tasks.some((t) => t.id === id));

// ---------- bulk routing (same heuristics as the classic page) ----------
export const REPORT_TERMS = ["report", "summary", "overview", "dashboard", "تقرير", "ملخص", "موجز", "لوحة", "تحليل البيانات"];
export const ACTION_TERMS = ["ACTION: create_customer", "ACTION: create_project", "ACTION: create_product", "ACTION: update_customer", "ACTION: update_project", "ACTION: update_product"];

export function splitReportTasks<T extends Pick<LegacyTask, "id" | "title" | "description">>(chosen: T[]): { reports: T[]; general: T[] } {
  const reports = chosen.filter((t) => REPORT_TERMS.some((term) => `${t.title} ${t.description || ""}`.toLocaleLowerCase().includes(term)));
  return { reports, general: chosen.filter((t) => !reports.some((r) => r.id === t.id)) };
}
/**
 * The classic page upper-cased the task text but compared it with lower-case terms ("ACTION: create_customer"), so this check
 * could never match and the button always said "no directive found". Both sides are now upper-cased (documented behaviour fix);
 * the backend still validates every directive.
 */
export function actionDirectiveTasks<T extends Pick<LegacyTask, "title" | "description">>(chosen: T[]): T[] {
  return chosen.filter((t) => ACTION_TERMS.some((term) => `${t.title}\n${t.description || ""}`.toUpperCase().includes(term.toUpperCase())));
}
export function batches(ids: number[], size = BULK_BATCH): number[][] {
  return Array.from({ length: Math.ceil(ids.length / size) }, (_, i) => ids.slice(i * size, (i + 1) * size));
}

// ---------- paging ----------
export function pageRange(offset: number, count: number, total: number): { from: number; to: number; total: number } {
  return { from: total === 0 ? 0 : offset + 1, to: Math.min(offset + count, total), total };
}
export const hasPrev = (offset: number) => offset > 0;
export const hasNext = (offset: number, total: number, size = TASK_PAGE_SIZE) => offset + size < total;
/** Same guard as the classic pager: never jump outside the data. */
export const validOffset = (offset: number, total: number) => !(offset < 0 || (offset >= total && total > 0));

// ---------- CSV (current page) ----------
/** Quotes a cell and neutralises spreadsheet formula injection (leading = + - @ get an apostrophe). */
export function csvCell(value: unknown): string {
  let text = String(value ?? "");
  if (/^[\s\u0000-\u001f]*[=+\-@]/.test(text)) text = "'" + text;
  return `"${text.replace(/"/g, '""')}"`;
}
export function tasksToCsv(rows: Pick<LegacyTask, "id" | "title" | "description" | "status" | "priority">[]): string {
  return ["id,title,description,status,priority", ...rows.map((t) => [t.id, t.title, t.description, t.status, t.priority].map(csvCell).join(","))].join("\r\n");
}

// ---------- preview / summary rows (rendered in a dialog instead of window.alert) ----------
export interface ResultRow { taskId: number; title: string; tone: "ok" | "warn" | "neutral"; fields: { label: string; value: string }[]; note?: string }
type T = (key: string) => string;
type Item = Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any

const ROUTE_KEYS: Record<string, string> = { internal_action: "ops_route_action", internal_report: "ops_route_report", ai_work_product: "ops_route_ai" };
export function routingRows(items: Item[], t: T): ResultRow[] {
  return items.map((i) => ({
    taskId: i.task_id, title: i.title ?? "", tone: i.route in ROUTE_KEYS ? "ok" : "warn",
    fields: [
      { label: t("ops_f_route"), value: t(ROUTE_KEYS[i.route] ?? "ops_route_blocked") },
      { label: t("ops_f_status"), value: statusText(i.status, t) },
    ],
    note: i.reason,
  }));
}
export function internalActionRows(items: Item[], t: T): ResultRow[] {
  return items.map((i) => ({
    taskId: i.task_id, title: i.title ?? "", tone: i.valid ? "ok" : "warn",
    fields: [
      { label: t("ops_f_action"), value: i.action || t("ops_none") },
      { label: t("ops_f_result"), value: i.valid ? t("ops_valid") : t("ops_invalid") },
    ],
    note: i.message,
  }));
}
export function lifecycleRows(items: Item[], t: T): ResultRow[] {
  return items.map((i) => i.found ? ({
    taskId: i.task_id, title: i.title ?? "", tone: "neutral" as const,
    fields: [
      { label: t("ops_f_status"), value: statusText(i.task_status, t) },
      { label: t("ops_f_lifecycle"), value: String(i.lifecycle ?? "") },
      { label: t("ops_f_events"), value: String(i.audit_event_count ?? 0) },
      { label: t("ops_f_lastEvent"), value: i.latest_event?.action || t("ops_none") },
    ],
    note: i.meaning,
  }) : ({ taskId: i.task_id, title: "", tone: "warn" as const, fields: [], note: i.message }));
}
export function statusText(status: string | undefined, t: T): string {
  if (!status) return "";
  const k = `st_${status}`; const v = t(k); return v === k ? status : v;
}
export function priorityText(priority: string, t: T): string {
  const k = `pr_${priority}`; const v = t(k); return v === k ? priority : v;
}

const HISTORY_KEYS: Record<string, string> = {
  "task.ai_output_generated": "ops_h_aiOk", "task.ai_output_failed": "ops_h_aiFail",
  "task.internal_report_generated": "ops_h_repOk", "task.internal_report_skipped": "ops_h_repSkip",
};
export const historyActionKey = (action: string) => HISTORY_KEYS[action] ?? "ops_h_status";

// ---------- task output as Markdown ----------
export interface MdLabels { taskNo: string; status: string; priority: string; description: string; noDescription: string; outputs: string; user: string; noTime: string }
export function taskOutputMarkdown(task: LegacyTask, comments: TaskComment[], labels: MdLabels, texts: { status: string; priority: string }, fmt: (iso: string) => string): string {
  return [`# ${task.title}`, ``, `- ${labels.taskNo}: ${task.id}`, `- ${labels.status}: ${texts.status}`, `- ${labels.priority}: ${texts.priority}`, ``, `## ${labels.description}`, task.description || labels.noDescription, ``, `## ${labels.outputs}`,
    ...comments.flatMap((c) => [``, `### ${c.full_name || labels.user} — ${c.created_at ? fmt(c.created_at) : labels.noTime}`, ``, c.body || ""])].join("\n");
}

// ---------- company records (the classic "business modules" panel) ----------
export const RECORD_MODULES = ["customers", "projects", "products", "finance", "knowledge", "automations", "agent-executions", "notifications", "audit"] as const;
export type RecordModule = (typeof RECORD_MODULES)[number];
/** Modules whose list endpoint takes limit/offset (automations returns the whole list). */
export const PAGED_MODULES: readonly string[] = ["customers", "projects", "products", "finance", "knowledge", "agent-executions", "notifications", "audit"];
/** Modules that have a dedicated page in the AURORA shell. */
export const DEDICATED_PAGE: Partial<Record<RecordModule, string>> = { customers: "/customers", projects: "/projects", products: "/products", finance: "/finance" };

/**
 * What each records endpoint requires. `perm`: an IAM permission. `roles`: the knowledge and automation endpoints have no
 * IAM permission on the server (they check a role list), so the same list is mirrored here. `member`: any active member.
 */
export type AccessRule = { perm: string } | { roles: readonly string[] } | { member: true };
export const RECORD_ACCESS: Record<RecordModule, { read: AccessRule; create?: AccessRule }> = {
  customers: { read: { perm: "crm.read" }, create: { perm: "crm.write" } },
  projects: { read: { perm: "projects.read" }, create: { perm: "projects.write" } },
  products: { read: { perm: "products.read" }, create: { perm: "products.write" } },
  finance: { read: { perm: "finance.read" }, create: { perm: "finance.write" } },
  knowledge: { read: { member: true }, create: { roles: ["owner", "admin", "manager", "operator"] } },
  automations: { read: { roles: ["owner", "admin", "manager"] }, create: { roles: ["owner", "admin"] } },
  "agent-executions": { read: { perm: "tasks.manage" } },
  notifications: { read: { member: true } },
  audit: { read: { perm: "audit.read" } },
};
const allows = (rule: AccessRule | undefined, can: Can, role: string | null | undefined): boolean =>
  !rule ? false : "perm" in rule ? can(rule.perm) : "roles" in rule ? !!role && rule.roles.includes(role) : !!role;
export function canReadRecord(module: string, can: Can, role: string | null | undefined): boolean {
  return allows(RECORD_ACCESS[module as RecordModule]?.read, can, role);
}
export function canCreateRecord(module: string, can: Can, role: string | null | undefined): boolean {
  return canReadRecord(module, can, role) && allows(RECORD_ACCESS[module as RecordModule]?.create, can, role);
}
export const readableModules = (can: Can, role: string | null | undefined): RecordModule[] => RECORD_MODULES.filter((m) => canReadRecord(m, can, role));

export interface RecordForm {
  name: string; email: string; description: string; stage: string; product_type: string; status: string; entry_type: string;
  category: string; amount: string; currency: string; title: string; body: string; trigger_event: string; action_type: string; config: string;
}
export const EMPTY_RECORD_FORM: RecordForm = {
  name: "", email: "", description: "", stage: "lead", product_type: "digital", status: "planned", entry_type: "income", category: "general",
  amount: "", currency: "USD", title: "", body: "", trigger_event: "task.created", action_type: "notify_admin", config: "{}",
};
export const PROJECT_STATUS_OPTIONS = ["planned", "active", "on_hold", "completed", "cancelled"];
export const PRODUCT_STATUS_OPTIONS = ["idea", "discovery", "development", "beta", "launched", "retired"];

/** Request bodies are exactly the ones the classic panel sent. Returns `error: "config"` when the automation JSON is invalid. */
export function buildRecordBody(module: string, f: RecordForm): { body: Record<string, unknown> } | { error: "config" | "module" } {
  switch (module) {
    case "customers": return { body: { name: f.name, email: f.email, stage: f.stage } };
    case "projects": return { body: { name: f.name, description: f.description, status: f.status } };
    case "products": return { body: { name: f.name, product_type: f.product_type, status: f.status, description: f.description, monthly_price: "0" } };
    case "finance": return { body: { entry_type: f.entry_type, category: f.category, description: f.description, amount_minor: Math.round(Number(f.amount) * 100), currency: f.currency } };
    case "knowledge": return { body: { title: f.title, body: f.body, tags: [] } };
    case "automations": {
      let config: unknown;
      try { config = JSON.parse(f.config); } catch { return { error: "config" }; }
      return { body: { name: f.name, trigger_event: f.trigger_event, action_type: f.action_type, config, is_enabled: false } };
    }
    default: return { error: "module" };
  }
}

/** Same field fallbacks as the classic table; unknown shapes fall back to a clipped JSON string. */
export function recordSummary(x: Record<string, any>): { id: string; primary: string; secondary: string } { // eslint-disable-line @typescript-eslint/no-explicit-any
  const primary = x.name || x.title || x.description || x.action || x.action_type || "—";
  const secondary = x.stage || x.status || x.entry_type || x.action_type || x.action || x.message || JSON.stringify(x).slice(0, 160);
  return { id: x.id === undefined || x.id === null ? "—" : String(x.id), primary: String(primary), secondary: String(secondary) };
}

/** Dictionary key prefix per module and field for the enum values the generic records table shows. */
const ENUM_PREFIX: Record<string, Record<string, string>> = {
  customers: { stage: "bz_cu_stage_" }, projects: { status: "bz_pj_status_" }, products: { status: "bz_pd_stage_" },
  finance: { entry_type: "ops_et_" }, automations: { action_type: "ops_ac_" }, "agent-executions": { status: "st_" },
};
const STATE_FIELDS = ["stage", "status", "entry_type", "action_type", "action", "message"];
function translateEnum(prefix: string, value: string, t: T): string {
  const k = `${prefix}${value}`; const v = t(k); return v === k ? value : v;
}
/**
 * The "state" cell of the records table with known enum values translated (customer stage, project status, product status
 * and type, finance entry type, ...). Same field choice as recordSummary; any unknown value or module falls back to the raw text.
 */
export function recordStateText(module: string, x: Record<string, any>, t: T): string { // eslint-disable-line @typescript-eslint/no-explicit-any
  const raw = recordSummary(x).secondary;
  const field = STATE_FIELDS.find((f) => x[f]);
  const prefix = field ? ENUM_PREFIX[module]?.[field] : undefined;
  if (!field || !prefix) return raw;
  const state = translateEnum(prefix, String(x[field]), t);
  return module === "products" && x.product_type ? `${state} · ${translateEnum("ops_pt_", String(x.product_type), t)}` : state;
}

// ---------- page tabs (kept compatible with the old in-page anchors) ----------
export const OPS_TABS = ["tasks", "planning", "agents", "records"] as const;
export type OpsTab = (typeof OPS_TABS)[number];
const HASH_TAB: Record<string, OpsTab> = { tasks: "tasks", "task-create": "tasks", dashboard: "tasks", ceo: "planning", planning: "planning", agents: "agents", "business-modules": "records", records: "records" };
export function tabFromHash(hash: string): OpsTab {
  return HASH_TAB[hash.replace(/^#/, "")] ?? "tasks";
}
export function hashForTab(tab: OpsTab): string { return tab === "planning" ? "#ceo" : tab === "records" ? "#business-modules" : `#${tab}`; }
