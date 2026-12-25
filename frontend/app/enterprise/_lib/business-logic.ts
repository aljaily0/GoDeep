/**
 * Pure logic for the business pages (customers, projects, products, finance, software factory).
 * No React, no I/O: unit-tested in node. Shapes mirror backend/app/api.py (legacy /api/companies/{id}/... endpoints).
 */

// ---------- permission gating (UI only; the backend enforces) ----------
export type BizModule = "customers" | "projects" | "products" | "finance" | "software";
export type BizAction = "read" | "create" | "edit" | "delete";

/**
 * The server permission each classic endpoint requires (backend/app/api.py). `can` is the session's server-backed check,
 * so a control is shown, and a list is fetched, only when the backend would accept the request. An action without an entry
 * has no endpoint and is never offered.
 */
export const BIZ_PERMS: Record<BizModule, Partial<Record<BizAction, string>>> = {
  customers: { read: "crm.read", create: "crm.write", edit: "crm.write", delete: "crm.delete" },
  projects: { read: "projects.read", create: "projects.write", edit: "projects.write", delete: "projects.delete" },
  products: { read: "products.read", create: "products.write", edit: "products.write", delete: "products.delete" },
  finance: { read: "finance.read", create: "finance.write" },
  software: { read: "software.read", create: "software.write", edit: "software.write" },
};
export function canBiz(can: (permission: string) => boolean, module: BizModule, action: BizAction): boolean {
  const perm = BIZ_PERMS[module][action];
  return !!perm && can(perm);
}

// ---------- vocabularies (values accepted by the backend) ----------
export const CUSTOMER_STAGES = ["lead", "qualified", "proposal", "customer", "lost"] as const;
export const PROJECT_STATUSES = ["active", "planned", "on_hold", "completed", "cancelled"] as const;
export const PRODUCT_STAGES = ["idea", "discovery", "development", "beta", "launched", "retired"] as const;
export const PRODUCT_TYPES = ["digital", "saas", "service"] as const;
export const SOFTWARE_STATUSES = ["backlog", "in_progress", "blocked", "done"] as const;
export const SOFTWARE_PRIORITIES = ["low", "medium", "high", "critical"] as const;
export const SOFTWARE_ROLES = ["cto", "analyst", "architect", "frontend", "backend", "database", "reviewer", "qa", "devsecops", "devops", "sre"] as const;

// ---------- grouping ----------
export interface Grouped<T> { groups: { key: string; items: T[] }[]; other: T[] }

/** Group by `keyOf` following `order`; values outside `order` are returned in `other` (never silently dropped). */
export function groupInOrder<T>(items: readonly T[], order: readonly string[], keyOf: (x: T) => string): Grouped<T> {
  const map = new Map<string, T[]>(order.map((k) => [k, []]));
  const other: T[] = [];
  for (const it of items) {
    const bucket = map.get(keyOf(it));
    if (bucket) bucket.push(it); else other.push(it);
  }
  return { groups: order.map((k) => ({ key: k, items: map.get(k) as T[] })), other };
}

export function countInOrder<T>(items: readonly T[], keyOf: (x: T) => string): Record<string, number> {
  const out: Record<string, number> = {};
  for (const it of items) { const k = keyOf(it); out[k] = (out[k] ?? 0) + 1; }
  return out;
}

// ---------- customers ----------
export interface Customer {
  id: number; name: string; email: string; phone: string; stage: string; source: string; notes: string; created_at: string | null;
}
/** Newest first, same order the API uses (id desc); used to keep order stable after optimistic updates. */
export function sortNewestFirst<T extends { id: number }>(items: readonly T[]): T[] {
  return [...items].sort((a, b) => b.id - a.id);
}
/** Stage distribution of the loaded customers as a share of the loaded set. Empty set -> all zeros. */
export function stageShares(counts: Record<string, number>, order: readonly string[]): { key: string; count: number; pct: number }[] {
  const total = order.reduce((n, k) => n + (counts[k] ?? 0), 0);
  return order.map((k) => ({ key: k, count: counts[k] ?? 0, pct: total === 0 ? 0 : Math.round(((counts[k] ?? 0) / total) * 1000) / 10 }));
}

// ---------- projects ----------
export interface Project {
  id: number; name: string; description: string; status: string; owner_user_id: number | null; start_at: string | null; due_at: string | null;
}
const OPEN_PROJECT = new Set(["planned", "active", "on_hold"]);
/** Overdue = a due date in the past on a project that is not finished or cancelled. */
export function isProjectOverdue(p: Pick<Project, "status" | "due_at">, now: Date): boolean {
  if (!p.due_at || !OPEN_PROJECT.has(p.status)) return false;
  const t = new Date(p.due_at).getTime();
  return !isNaN(t) && t < now.getTime();
}
/** Within a group: overdue first, then earliest due date, then newest id. Projects without a due date go after dated ones. */
export function sortProjects(items: readonly Project[], now: Date): Project[] {
  const due = (p: Project) => { const t = p.due_at ? new Date(p.due_at).getTime() : NaN; return isNaN(t) ? Infinity : t; };
  return [...items].sort((a, b) => {
    const oa = isProjectOverdue(a, now) ? 0 : 1, ob = isProjectOverdue(b, now) ? 0 : 1;
    if (oa !== ob) return oa - ob;
    const da = due(a), db = due(b);
    if (da !== db) return da < db ? -1 : 1;
    return b.id - a.id;
  });
}

// ---------- products ----------
export interface Product { id: number; name: string; product_type: string; status: string; description: string; monthly_price: string; created_at?: string | null }
export function filterByType<T extends { product_type: string }>(items: readonly T[], type: string): T[] {
  return type === "" ? [...items] : items.filter((x) => x.product_type === type);
}
/** monthly_price is free text with no currency. "" / "0" / "0.00" mean "not set"; anything else is shown exactly as stored. */
export function priceText(raw: string | null | undefined): string | null {
  const s = (raw ?? "").trim();
  if (s === "") return null;
  const n = Number(s);
  return Number.isFinite(n) && n === 0 ? null : s;
}

// ---------- finance ----------
export interface FinanceEntry {
  id: number; entry_type: string; category: string; description: string; amount_minor: number; currency: string; entry_date: string | null;
}
export interface CurrencyTotals { income_minor: number; expense_minor: number; net_minor: number }
export interface CurrencySummary extends CurrencyTotals { currency: string; /** expense / income in percent (rounded, may exceed 100); null when there is no income. */ expensePct: number | null }

/**
 * Turn the server's `totals_by_currency` into one row per currency, sorted by currency code. Currencies are NEVER merged.
 * Rows whose numbers are not finite are dropped rather than shown as zero.
 */
export function summariseCurrencies(totals: Record<string, CurrencyTotals> | null | undefined): CurrencySummary[] {
  if (!totals) return [];
  return Object.keys(totals).sort().flatMap((currency) => {
    const t = totals[currency];
    if (![t?.income_minor, t?.expense_minor, t?.net_minor].every((n) => typeof n === "number" && Number.isFinite(n))) return [];
    return [{ currency, ...t, expensePct: t.income_minor > 0 ? Math.round((t.expense_minor / t.income_minor) * 100) : null }];
  });
}

/** Minor units -> "1,234.50" style digits with exactly two decimals, as the classic page did (/100). `locale` only picks digit shapes/separators. */
export function formatMinor(minor: number, locale = "en"): string {
  const sign = minor < 0 ? "-" : "";
  return sign + new Intl.NumberFormat(locale, { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(Math.abs(minor) / 100);
}

/** Same conversion the classic form used: Math.round(Number(input) * 100). Returns null when it is not a positive amount the API accepts. */
export function toMinorUnits(input: string): number | null {
  const s = input.trim();
  if (s === "") return null;
  const n = Number(s);
  if (!Number.isFinite(n) || n <= 0) return null;
  const minor = Math.round(n * 100);
  return minor >= 1 && minor <= 10 ** 12 ? minor : null;
}
export function isCurrencyCode(c: string): boolean { return /^[A-Za-z]{3}$/.test(c.trim()); }

export function filterEntriesByType<T extends { entry_type: string }>(items: readonly T[], type: string): T[] {
  return type === "" ? [...items] : items.filter((x) => x.entry_type === type);
}
/** Currencies present in the loaded entries plus those already known (keeps the chip list stable while a currency filter is active). */
export function knownCurrencies(prev: readonly string[], totals: Record<string, unknown> | null | undefined, entries: readonly { currency: string }[]): string[] {
  const set = new Set(prev);
  if (totals) Object.keys(totals).forEach((c) => set.add(c));
  entries.forEach((e) => set.add(e.currency));
  return [...set].sort();
}

// ---------- software factory ----------
export interface SoftwareProject { id: number; name: string; objective: string; status: string; requirements: string[]; created_at: string; updated_at: string }
export interface SoftwareTask {
  id: number; project_id: number; title: string; description: string; role: string; status: string; priority: string;
  dependencies: number[]; created_at: string; updated_at: string;
}
export interface SoftwareRun { id: number; task_id: number; status: string; execution_mode: string; request_id: string; approval_note: string; created_at: string }

const PRIORITY_RANK: Record<string, number> = { critical: 0, high: 1, medium: 2, low: 3 };
export function sortSoftwareTasks(items: readonly SoftwareTask[]): SoftwareTask[] {
  return [...items].sort((a, b) => (PRIORITY_RANK[a.priority] ?? 9) - (PRIORITY_RANK[b.priority] ?? 9) || a.id - b.id);
}
/** Dependencies of `task` that are not done among the loaded tasks. A dependency that is not loaded is reported as unfinished-unknown only if listed. */
export function unfinishedDependencies(task: Pick<SoftwareTask, "dependencies">, all: readonly Pick<SoftwareTask, "id" | "status">[]): number[] {
  const byId = new Map(all.map((t) => [t.id, t.status]));
  return (task.dependencies ?? []).filter((id) => byId.get(id) !== "done");
}
export function softwareProgress(tasks: readonly Pick<SoftwareTask, "status">[]): { done: number; total: number; pct: number } {
  const total = tasks.length, done = tasks.filter((t) => t.status === "done").length;
  return { done, total, pct: total === 0 ? 0 : Math.round((done / total) * 100) };
}
export function runsByTask(runs: readonly SoftwareRun[]): Map<number, SoftwareRun[]> {
  const m = new Map<number, SoftwareRun[]>();
  for (const r of runs) m.set(r.task_id, [...(m.get(r.task_id) ?? []), r]);
  for (const [k, v] of m) m.set(k, v.sort((a, b) => b.id - a.id));
  return m;
}
/** Same rule as the classic window.prompt: a reason shorter than 5 characters (trimmed) is not submitted. */
export function isValidApprovalNote(note: string): boolean { return note.trim().length >= 5; }
/** New request id for a run request; unique per click, matches the backend pattern ^[A-Za-z0-9._:-]{8,100}$. */
export function newRunRequestId(now = Date.now(), rand = Math.random()): string {
  return `ui-${now}-${rand.toString(36).slice(2, 10).padEnd(8, "0")}`;
}
