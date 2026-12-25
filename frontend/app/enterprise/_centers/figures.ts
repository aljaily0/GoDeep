/**
 * Pure view shaping and figure computation for the specialised centers. No React, no I/O: unit-tested in node.
 * Every number is derived from records that were actually loaded; callers say so when the load is partial.
 */

// ---------- customers (relationship view) ----------
export interface CustomerFigures { total: number; open: number; won: number; lost: number; /** won / (won + lost) in percent; null when nothing is decided yet. */ winRate: number | null }
export function customerFigures(items: readonly { stage: string }[]): CustomerFigures {
  const n = (s: string) => items.filter((c) => c.stage === s).length;
  const won = n("customer"), lost = n("lost"), decided = won + lost;
  return { total: items.length, open: n("lead") + n("qualified") + n("proposal"), won, lost, winRate: decided === 0 ? null : Math.round((won / decided) * 100) };
}
/** Newest records first (highest id), for the "recently added" side panel. */
export function newest<T extends { id: number }>(items: readonly T[], n: number): T[] {
  return [...items].sort((a, b) => b.id - a.id).slice(0, n);
}
/** Open relationships with no way to write to them. */
export function missingContact<T extends { stage: string; email?: string | null; phone?: string | null }>(items: readonly T[]): T[] {
  return items.filter((c) => c.stage !== "lost" && !c.email?.trim() && !c.phone?.trim());
}

// ---------- products (catalogue) ----------
export interface ProductFigures { total: number; pipeline: number; launched: number; retired: number }
export function productFigures(items: readonly { status: string }[]): ProductFigures {
  const n = (...s: string[]) => items.filter((p) => s.includes(p.status)).length;
  return { total: items.length, pipeline: n("idea", "discovery", "development", "beta"), launched: n("launched"), retired: n("retired") };
}
/** Short monogram for a catalogue tile: first letter of the first two words. */
export function monogram(name: string): string {
  return name.trim().split(/\s+/).slice(0, 2).map((w) => Array.from(w)[0] ?? "").join("").toLocaleUpperCase();
}

// ---------- projects (portfolio) ----------
export interface PortfolioFigures { total: number; active: number; planned: number; onHold: number; closed: number }
export function portfolioFigures(items: readonly { status: string }[]): PortfolioFigures {
  const n = (...s: string[]) => items.filter((p) => s.includes(p.status)).length;
  return { total: items.length, active: n("active"), planned: n("planned"), onHold: n("on_hold"), closed: n("completed", "cancelled") };
}
/**
 * Share of the planned time window that has passed (0..100). This is TIME, not work progress (the server stores none).
 * null when either date is missing, unreadable, or the window is not positive.
 */
export function scheduleElapsed(start: string | null, due: string | null, now: Date): number | null {
  if (!start || !due) return null;
  const a = new Date(start).getTime(), b = new Date(due).getTime();
  if (isNaN(a) || isNaN(b) || b <= a) return null;
  return Math.min(100, Math.max(0, Math.round(((now.getTime() - a) / (b - a)) * 100)));
}
export interface Segment { key: string; count: number; pct: number }
export function segments(order: readonly string[], keys: readonly string[]): Segment[] {
  const total = keys.filter((k) => order.includes(k)).length;
  return order.map((key) => {
    const count = keys.filter((k) => k === key).length;
    return { key, count, pct: total === 0 ? 0 : Math.round((count / total) * 100) };
  });
}

// ---------- finance (ledger) ----------
export interface LedgerRow { id: number; entry_type: string; amount_minor: number; currency: string; entry_date: string | null }
export interface LedgerTotal { currency: string; income_minor: number; expense_minor: number; net_minor: number }
export interface LedgerMonth<T> { /** YYYY-MM in local time, "" when the entry has no readable date */ month: string; entries: T[]; totals: LedgerTotal[] }

/** Integer minor-unit sums per currency. Currencies are never merged. */
export function ledgerTotals(entries: readonly LedgerRow[]): LedgerTotal[] {
  const map = new Map<string, LedgerTotal>();
  for (const e of entries) {
    const t = map.get(e.currency) ?? { currency: e.currency, income_minor: 0, expense_minor: 0, net_minor: 0 };
    if (e.entry_type === "income") t.income_minor += e.amount_minor;
    else if (e.entry_type === "expense") t.expense_minor += e.amount_minor;
    t.net_minor = t.income_minor - t.expense_minor;
    map.set(e.currency, t);
  }
  return [...map.values()].sort((a, b) => a.currency.localeCompare(b.currency));
}
export function monthKey(iso: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  return isNaN(d.getTime()) ? "" : `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}
/** Group into statement periods, newest month first, keeping the server's order inside a month; undated entries last. */
export function ledgerMonths<T extends LedgerRow>(entries: readonly T[]): LedgerMonth<T>[] {
  const map = new Map<string, T[]>();
  for (const e of entries) { const k = monthKey(e.entry_date); const l = map.get(k); if (l) l.push(e); else map.set(k, [e]); }
  return [...map.keys()].sort((a, b) => (a === "" ? 1 : b === "" ? -1 : b.localeCompare(a)))
    .map((month) => ({ month, entries: map.get(month) as T[], totals: ledgerTotals(map.get(month) as T[]) }));
}

// ---------- software factory (build pipeline) ----------
/** Runs that wait for a human, oldest first (longest waiting at the top). */
export function awaitingApproval<T extends { id: number; status: string }>(runs: readonly T[]): T[] {
  return runs.filter((r) => r.status === "awaiting_approval").sort((a, b) => a.id - b.id);
}

// ---------- agents (fleet) ----------
export interface FleetFigures { agents: number; runs: number; running: number; attention: number; awaiting: number }
export function fleetFigures(rows: readonly { runs: number; running: number; failed: number; blocked: number; awaitingApproval: number }[]): FleetFigures {
  return rows.reduce((f, r) => ({ agents: f.agents + 1, runs: f.runs + r.runs, running: f.running + r.running, attention: f.attention + r.failed + r.blocked, awaiting: f.awaiting + r.awaitingApproval }),
    { agents: 0, runs: 0, running: 0, attention: 0, awaiting: 0 });
}
/** One word for an agent's execution state, most urgent first. */
export type AgentState = "running" | "attention" | "awaiting" | "idle";
export function agentState(r: { running: number; awaitingApproval: number; lastStatus: string | null }): AgentState {
  if (r.running > 0) return "running";
  if (r.lastStatus === "failed" || r.lastStatus === "blocked") return "attention";
  if (r.awaitingApproval > 0) return "awaiting";
  return "idle";
}

// ---------- unavailable centers ----------
export interface UnavailableInfo { slug: string; related: { href: string; labelKey: string; perm: string }[] }
const AUDIT = { href: "/enterprise/audit", labelKey: "nav_audit", perm: "audit.read" };
const AIG = { href: "/enterprise/ai-governance", labelKey: "AIG_nav", perm: "security.read" };
const JOURNEY = { href: "/enterprise/engineering", labelKey: "ENG_nav", perm: "tasks.read" };
/** Planned centers with no backend. `related` points only at live pages that exist today. */
export const UNAVAILABLE_CENTERS: readonly UnavailableInfo[] = [
  { slug: "deployment", related: [JOURNEY] },
  { slug: "evolution", related: [JOURNEY] },
  { slug: "verification", related: [JOURNEY] },
  { slug: "models", related: [AIG] },
  { slug: "soc", related: [AUDIT, AIG] },
  { slug: "noc", related: [] },
  { slug: "assets", related: [] },
  { slug: "continuity", related: [] },
];
export function unavailableInfo(slug: string): UnavailableInfo | null {
  return UNAVAILABLE_CENTERS.find((c) => c.slug === slug) ?? null;
}
