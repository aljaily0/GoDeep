/** Pure derivations for the Tasks board/list. */
import type { Task } from "./types";

export const LANES = ["pending", "approved", "in_progress", "completed", "rejected"] as const;
export type Lane = (typeof LANES)[number];
const PRIORITY_RANK: Record<string, number> = { urgent: 4, high: 3, medium: 2, low: 1 };

export function isOverdue(t: Task, now: Date = new Date()): boolean {
  if (!t.due_at || t.status === "completed" || t.status === "rejected") return false;
  const d = new Date(t.due_at).getTime();
  return !isNaN(d) && d < now.getTime();
}

export interface TaskFilters { priority: string; query: string; overdueOnly: boolean; mineOnly: boolean }
export const NO_TASK_FILTERS: TaskFilters = { priority: "", query: "", overdueOnly: false, mineOnly: false };

export function filterTasks(items: Task[], f: TaskFilters, meId: number | null, now: Date = new Date()): Task[] {
  const q = f.query.trim().toLowerCase();
  return items.filter((t) => {
    if (f.priority && t.priority !== f.priority) return false;
    if (f.overdueOnly && !isOverdue(t, now)) return false;
    if (f.mineOnly && (meId === null || t.assigned_to !== meId)) return false;
    if (!q) return true;
    return t.title.toLowerCase().includes(q) || (t.description ?? "").toLowerCase().includes(q) || `#${t.id}` === q || String(t.id) === q;
  });
}

/** Inside a lane: highest priority first, then earliest due date (undated last), then newest id. */
export function sortTasks(items: Task[]): Task[] {
  return [...items].sort((a, b) => {
    const pr = (PRIORITY_RANK[b.priority] ?? 0) - (PRIORITY_RANK[a.priority] ?? 0);
    if (pr) return pr;
    const da = a.due_at ? new Date(a.due_at).getTime() : Infinity, db = b.due_at ? new Date(b.due_at).getTime() : Infinity;
    if (da !== db) return da < db ? -1 : 1;
    return b.id - a.id;
  });
}

/** One lane per known status in workflow order, even when empty; tasks with an unknown status go to `other`. */
export function groupByLane(items: Task[]): { lanes: { lane: Lane; items: Task[] }[]; other: Task[] } {
  const by = new Map<string, Task[]>(LANES.map((l) => [l, []]));
  const other: Task[] = [];
  for (const t of items) (by.get(t.status) ?? other).push(t);
  return { lanes: LANES.map((lane) => ({ lane, items: sortTasks(by.get(lane)!) })), other: sortTasks(other) };
}

export function countByStatus(items: Task[]): Record<string, number> {
  const c: Record<string, number> = {};
  for (const t of items) c[t.status] = (c[t.status] ?? 0) + 1;
  return c;
}

/** The only transitions the API offers (start: approved -> in_progress, complete: in_progress -> completed). */
export function nextAction(t: Task): "start" | "complete" | null {
  if (t.status === "approved") return "start";
  if (t.status === "in_progress") return "complete";
  return null;
}

/** Position of a status in the happy path pending > approved > in_progress > completed (-1 for rejected/unknown). */
export const PATH = ["pending", "approved", "in_progress", "completed"] as const;
export const pathIndex = (status: string) => PATH.indexOf(status as (typeof PATH)[number]);
