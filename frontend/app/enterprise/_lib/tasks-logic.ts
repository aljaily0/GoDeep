/** Pure derivations for the Tasks board/list. */
import type { Task } from "./types";
import type { JourneyEntry, JourneyStep, StepState } from "../_journey/model";
import { eventFactLabelKey, eventFacts, eventTitleKey, eventTone, mergeEvents } from "./engineering-logic";
import type { TaskEvent } from "./engineering-logic";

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

// ------------------------------------------------------------------------------------------------------ journey
/** v1 task JSON also carries the precise journey_state (backend task_lifecycle). */
export type JourneyTask = Task & { journey_state?: string | null };
/** GET /tasks/{id}/events rows also carry the legacy status before and after the operation. */
export type TaskLifecycleEvent = TaskEvent & { from_status?: string | null; to_status?: string | null };

export function taskStatusTone(status: string): "warning" | "info" | "success" | "error" | "neutral" {
  return status === "pending" ? "warning" : status === "approved" || status === "in_progress" ? "info" : status === "completed" ? "success" : status === "rejected" ? "error" : "neutral";
}

const DETAIL_STATES = ["ANALYZING", "PLANNING", "AWAITING_APPROVAL", "VERIFYING", "FAILED", "CANCELLED", "EXPIRED"];
/** Label key of the journey state, only when it adds information to the five legacy statuses. */
export function journeyStateKey(_status: string, state: string | null | undefined): string | null {
  return state && DETAIL_STATES.includes(state) ? `JR_js_${state}` : null;
}

/**
 * Steps of the four-stage path. A rejected task is marked failed at the step it was in when the server recorded the
 * rejection (event from_status); without that record no progress is claimed. An unknown status shows no progress.
 */
export function taskJourneySteps(status: string, events: TaskLifecycleEvent[] = []): JourneyStep[] {
  const ordered = mergeEvents([], events) as TaskLifecycleEvent[];
  let at = pathIndex(status);
  let currentState: StepState = status === "completed" ? "done" : status === "pending" ? "blocked" : "current";
  if (status === "rejected") {
    const closing = [...ordered].reverse().find((e) => e.to_status === "rejected");
    at = closing?.from_status ? pathIndex(closing.from_status) : -1;
    currentState = "failed";
  }
  const reachedAt = (step: string): string | null => {
    for (let i = ordered.length - 1; i >= 0; i--) if (ordered[i].to_status === step && ordered[i].from_status !== step) return ordered[i].occurred_at;
    return null;
  };
  return PATH.map((step, i) => {
    const state: StepState = at < 0 || i > at ? "upcoming" : i < at ? "done" : currentState;
    return { id: step, labelKey: `st_${step}`, state, at: state === "upcoming" || state === "failed" ? null : reachedAt(step) };
  });
}

export function taskEntries(events: TaskLifecycleEvent[]): JourneyEntry[] {
  return (mergeEvents([], events) as TaskLifecycleEvent[]).map((e) => {
    const tone = eventTone(e);
    return {
      id: String(e.seq), at: e.occurred_at,
      titleKey: e.operation === "content_changed" ? "JR_ev_content_changed" : eventTitleKey(e.operation),
      tone: tone === "error" || tone === "success" || tone === "warning" || tone === "info" ? tone : "neutral",
      by: e.actor_user_id ?? null, byKind: e.actor_kind ?? null, reason: e.reason ?? "",
      facts: eventFacts(e).map((f) => ({ labelKey: eventFactLabelKey(f.key), value: f.value })),
    };
  });
}

/** Operations only the engineering workflow records (backend ENGINEERING_OPERATIONS). */
const ENGINEERING_OPS = new Set(["analysis_started", "analysis_failed", "plan_ready", "plan_approved", "plan_changes_requested",
  "execution_requested", "execution_started", "verification_started", "execution_failed", "execution_cancelled", "result_accepted", "result_rejected"]);
export const isEngineeringTask = (events: Pick<TaskEvent, "operation">[]) => events.some((e) => ENGINEERING_OPS.has(e.operation));

export type TransitionBlock = "none" | "noRight" | "assignedOther" | "engineering";
/**
 * Why the start/complete button is unavailable (null = may be tried; the server still decides). Mirrors the backend:
 * tasks.update permission, operators only advance their own or unassigned tasks, engineering tasks only move through
 * their own workflow.
 */
export function transitionBlock(t: Task, who: { meId: number | null; role: string; canUpdate: boolean; engineering?: boolean }): TransitionBlock | null {
  if (!nextAction(t)) return "none";
  if (who.engineering) return "engineering";
  if (!who.canUpdate) return "noRight";
  if (who.role === "operator" && t.assigned_to !== null && t.assigned_to !== who.meId) return "assignedOther";
  return null;
}

/**
 * Count shown on a status segment: the server's total (workflow overview) when known, otherwise the number among the
 * loaded tasks, which is only exact once every page is loaded.
 */
export function statusCount(status: string, server: Record<string, number> | null, loaded: Record<string, number>, complete: boolean): number | undefined {
  if (server) return server[status] ?? 0;
  return complete ? loaded[status] ?? 0 : undefined;
}

/** A row that changed status after a transition leaves a status-filtered list without waiting for a reload. */
export const matchingStatus = <T extends Task>(items: T[], status: string): T[] => (status ? items.filter((t) => t.status === status) : items);
