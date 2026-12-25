/** Pure derivations for the Audit evidence timeline. The API has no server-side filters: everything here works on loaded events. */
import type { AuditEvent, AuditVerifyResult } from "./types";
import { dayKey } from "./time";

export interface AuditFilters { category: string; action: string; actor: string; resource: string; query: string }
export const NO_AUDIT_FILTERS: AuditFilters = { category: "", action: "", actor: "", resource: "", query: "" };

/** Event category = the part of the action before the first dot (`task.created` -> `task`). */
export const categoryOf = (action: string) => (action.includes(".") ? action.slice(0, action.indexOf(".")) : action);
export const actorKey = (e: AuditEvent) => (e.actor_user_id === null ? "system" : String(e.actor_user_id));

export function filterAudit(items: AuditEvent[], f: AuditFilters): AuditEvent[] {
  const q = f.query.trim().toLowerCase();
  return items.filter((e) => {
    if (f.category && categoryOf(e.action) !== f.category) return false;
    if (f.action && e.action !== f.action) return false;
    if (f.actor && actorKey(e) !== f.actor) return false;
    if (f.resource && (e.target_type ?? "") !== f.resource) return false;
    if (!q) return true;
    return [e.action, e.target_type ?? "", e.target_id ?? "", e.correlation_id ?? "", String(e.seq), `#${e.actor_user_id ?? ""}`]
      .some((v) => v.toLowerCase().includes(q));
  });
}

export function activeFilterCount(f: AuditFilters): number {
  return (Object.keys(f) as (keyof AuditFilters)[]).filter((k) => f[k].trim() !== "").length;
}

/** Distinct, sorted option values that really occur in the loaded events (so every option yields at least one row). */
export function auditOptions(items: AuditEvent[]) {
  const uniq = (xs: string[]) => Array.from(new Set(xs)).sort((a, b) => a.localeCompare(b));
  return {
    categories: uniq(items.map((e) => categoryOf(e.action))),
    actions: uniq(items.map((e) => e.action)),
    actors: uniq(items.map(actorKey)),
    resources: uniq(items.map((e) => e.target_type ?? "").filter(Boolean)),
  };
}

export interface DayGroup<T> { key: string; items: T[] }
/** Groups into local-day buckets. Order of buckets and of events inside them follows the input order (the API returns newest first). */
export function groupByDay(items: AuditEvent[]): DayGroup<AuditEvent>[] {
  const out: DayGroup<AuditEvent>[] = [];
  for (const e of items) {
    const k = dayKey(e.occurred_at) || "unknown";
    const last = out[out.length - 1];
    if (last && last.key === k) last.items.push(e);
    else out.push({ key: k, items: [e] });
  }
  return out;
}

/** Tone for a row: denials and integrity problems read as warnings/errors, everything else neutral. Based on the action name only. */
export function auditTone(action: string): "neutral" | "warning" | "error" | "success" {
  if (/(denied|forbidden|mismatch|failed|invalid)/.test(action)) return "error";
  if (/(kill_switch|reject|expired|break_glass)/.test(action)) return "warning";
  if (/(granted|approved|created|completed|consumed)$/.test(action)) return "success";
  return "neutral";
}

export type VerifyState = "idle" | "busy" | "intact" | "broken" | "failed";
/** The integrity status shown at the top of the explorer. "intact" only when the server said `valid: true`. */
export function verifyState(busy: boolean, result: AuditVerifyResult | null, error: unknown): VerifyState {
  if (busy) return "busy";
  if (error) return "failed";
  if (!result) return "idle";
  return result.valid === true ? "intact" : "broken";
}
export const VERIFY_TONE: Record<VerifyState, "neutral" | "info" | "success" | "error" | "warning"> = {
  idle: "neutral", busy: "info", intact: "success", broken: "error", failed: "warning",
};
