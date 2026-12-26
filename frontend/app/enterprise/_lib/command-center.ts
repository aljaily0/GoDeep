/**
 * Pure derivations for the Command Center: what to fetch for a role, what needs attention, block states, freshness.
 * Inputs are real API payloads; nothing here invents data and unknown (null) inputs are never guessed.
 */
import { stepStates } from "../../_design-system/components/ui-logic";
import type { StepState } from "../../_design-system/components/ui-logic";
import { STAGE_META, isKnownStage } from "./engineering-logic";
import type { JourneySummary, StageGroup } from "./engineering-logic";
import type { AgentExecution, Approval, AuditVerifyResult, KillSwitchState, WorkflowOverview } from "./types";

// ------------------------------------------------------------------------------------------------ permission gating
export const SOURCE_PERMS = {
  overview: "tasks.read", approvalSummary: "tasks.read", pendingList: "tasks.read", recentTasks: "tasks.read",
  journeys: "tasks.read", executions: "agents.read", kill: "agents.read", audit: "audit.read",
} as const;
export type SourceId = keyof typeof SOURCE_PERMS;
export const SOURCE_IDS = Object.keys(SOURCE_PERMS) as SourceId[];
export type PermStatus = "loading" | "ready" | "error";

/** Which endpoints this user may call. Fails closed: nothing is allowed until the permissions are loaded. */
export function gateSources(permStatus: PermStatus, can: (permission: string) => boolean): Record<SourceId, boolean> {
  const out = {} as Record<SourceId, boolean>;
  for (const id of SOURCE_IDS) out[id] = permStatus === "ready" && can(SOURCE_PERMS[id]);
  return out;
}

export type BlockState = "permLoading" | "permError" | "forbidden" | "loading" | "error" | "ready";
export interface SourceSnapshot { status: "idle" | "loading" | "ready" | "error"; data: unknown }
/** Loaded data wins over a reload in progress or a failed reload (the stale case is reported separately). */
export function blockState(permStatus: PermStatus, allowed: boolean, res: SourceSnapshot): BlockState {
  if (permStatus === "loading") return "permLoading";
  if (permStatus === "error") return "permError";
  if (!allowed) return "forbidden";
  if (res.data !== null) return "ready";
  return res.status === "error" ? "error" : "loading";
}

export interface Coverage { loading: boolean; failed: SourceId[]; stale: SourceId[]; excluded: SourceId[] }
/** What the attention zone could and could not check. `excluded` = no permission, so it was never requested. */
export function coverage(ids: SourceId[], gate: Record<SourceId, boolean>, res: Record<SourceId, SourceSnapshot>): Coverage {
  const allowed = ids.filter((i) => gate[i]);
  return {
    loading: allowed.some((i) => res[i].data === null && res[i].status !== "error"),
    failed: allowed.filter((i) => res[i].data === null && res[i].status === "error"),
    stale: allowed.filter((i) => res[i].data !== null && res[i].status === "error"),
    excluded: ids.filter((i) => !gate[i]),
  };
}

// ------------------------------------------------------------------------------------------------ approvals
/** Pending = status pending and not past its expiry. Oldest first, as the backend returns them (created asc). */
export function pendingApprovals(items: Approval[], now: Date = new Date()): Approval[] {
  return items.filter((a) => a.status === "pending" && (!a.expires_at || new Date(a.expires_at).getTime() > now.getTime()));
}

export interface ApprovalFigures { count: number; pastDeadline: number; own: number }
/**
 * The count is the server's own total from /approvals/summary (never the length of a capped list). The pending list only
 * annotates it (past deadline / requested by me), and only when it was loaded completely; otherwise those are 0.
 */
export function approvalFigures(
  summary: { counts: Record<string, number> } | null,
  list: { items: Approval[]; truncated: boolean } | null,
  meId: number | null, now: Date = new Date(),
): ApprovalFigures | null {
  if (!summary) return null;
  const count = summary.counts.pending ?? 0;
  if (!list || list.truncated) return { count, pastDeadline: 0, own: 0 };
  const stored = list.items.filter((a) => a.status === "pending");
  const open = pendingApprovals(stored, now);
  return { count, pastDeadline: Math.min(count, stored.length - open.length), own: meId === null ? 0 : open.filter((a) => a.requested_by === meId).length };
}

// ------------------------------------------------------------------------------------------------ work
export interface ExecutionSummary { total: number; running: number; succeeded: number; failed: number; blocked: number; attention: number }
export function summariseExecutions(items: AgentExecution[]): ExecutionSummary {
  const c = (st: string) => items.filter((e) => e.status === st).length;
  const failed = c("failed"), blocked = c("blocked");
  return { total: items.length, running: c("running"), succeeded: c("succeeded"), failed, blocked, attention: failed + blocked };
}

export const TASK_ORDER = ["pending", "approved", "in_progress", "completed", "rejected"] as const;
export interface TaskCount { status: (typeof TASK_ORDER)[number]; count: number }
/** True server totals per status; a status the server did not report is zero. */
export function taskCounts(o: WorkflowOverview): { items: TaskCount[]; total: number } {
  const items = TASK_ORDER.map((status) => ({ status, count: o.counts[status] ?? 0 }));
  return { items, total: items.reduce((n, i) => n + i.count, 0) };
}

export interface JourneyFigures { inProgress: JourneySummary[]; awaiting: number; failed: number }
/** Terminal stages are not "in progress". An unknown stage is kept (not terminal), as in the journey workspace. */
export function journeyFigures(items: JourneySummary[]): JourneyFigures {
  return {
    inProgress: items.filter((j) => !(isKnownStage(j.stage) && STAGE_META[j.stage].terminal)),
    awaiting: items.filter((j) => j.stage === "awaiting_approval" || j.stage === "awaiting_review").length,
    failed: items.filter((j) => j.stage === "failed").length,
  };
}

export const JOURNEY_GROUPS: readonly StageGroup[] = ["intake", "planning", "execution", "review", "final"];
/** Coarse progress of a journey from the server's stage; an unknown stage shows no progress. */
export function journeySteps(stage: string): { group: StageGroup; state: StepState }[] {
  const at = isKnownStage(stage) ? STAGE_META[stage].group : null;
  const states = stepStates([...JOURNEY_GROUPS], at, stage === "completed" ? "done" : stage === "failed" || stage === "rejected" ? "failed" : "current");
  return JOURNEY_GROUPS.map((group, i) => ({ group, state: states[i] }));
}

// ------------------------------------------------------------------------------------------------ attention
export type Severity = "critical" | "warning" | "info";
const SEVERITY_RANK: Record<Severity, number> = { critical: 0, warning: 1, info: 2 };
export interface AttentionNote { key: string; params: Record<string, number> }
export interface AttentionItem { id: string; severity: Severity; count: number | null; labelKey: string; href: string; notes: AttentionNote[] }
export interface AttentionInput {
  approvals: ApprovalFigures | null;
  overview: WorkflowOverview | null;
  journeys: { figures: JourneyFigures; window: number } | null;
  executions: { summary: ExecutionSummary; window: number } | null;
  kill: KillSwitchState | null;
  integrity: AuditVerifyResult | null;
}

/** Items that need a human, most severe first. Zero and unknown sources are simply absent. */
export function buildAttention(i: AttentionInput): AttentionItem[] {
  const out: AttentionItem[] = [];
  const add = (id: string, severity: Severity, count: number | null, labelKey: string, href: string, notes: AttentionNote[] = []) =>
    out.push({ id, severity, count, labelKey, href, notes });
  if (i.integrity && !i.integrity.valid) add("integrity", "critical", null, "CC_attnIntegrity", "/enterprise/audit");
  if (i.kill && (i.kill.active || i.kill.global_active)) add("kill", "critical", null, "CC_attnKill", "/enterprise/agents");
  if (i.executions?.summary.attention) {
    add("executions", "critical", i.executions.summary.attention, "CC_attnExecutions", "/enterprise/agents",
      [{ key: "CC_noteExecWindow", params: { n: i.executions.window } }]);
  }
  if (i.journeys?.figures.failed) {
    add("journeysFailed", "critical", i.journeys.figures.failed, "CC_attnJourneysFailed", "/enterprise/engineering",
      [{ key: "CC_noteJourneyWindow", params: { n: i.journeys.window } }]);
  }
  if (i.approvals?.count) {
    const notes: AttentionNote[] = [];
    if (i.approvals.pastDeadline) notes.push({ key: "CC_notePastDeadline", params: { n: i.approvals.pastDeadline } });
    if (i.approvals.own) notes.push({ key: "CC_noteOwn", params: { n: i.approvals.own } });
    add("approvals", "warning", i.approvals.count, "CC_attnApprovals", "/enterprise/approvals", notes);
  }
  if (i.journeys?.figures.awaiting) {
    add("journeysAwaiting", "warning", i.journeys.figures.awaiting, "CC_attnJourneysAwaiting", "/enterprise/engineering",
      [{ key: "CC_noteJourneyWindow", params: { n: i.journeys.window } }]);
  }
  if (i.overview?.overdue_count) add("overdue", "warning", i.overview.overdue_count, "CC_attnOverdue", "/enterprise/tasks");
  if (i.overview?.counts.pending) add("tasksPending", "info", i.overview.counts.pending, "CC_attnTasksPending", "/enterprise/tasks");
  if (i.overview?.counts.approved) add("tasksApproved", "info", i.overview.counts.approved, "CC_attnTasksApproved", "/enterprise/tasks");
  return out.sort((a, b) => SEVERITY_RANK[a.severity] - SEVERITY_RANK[b.severity]);
}

// ------------------------------------------------------------------------------------------------ freshness / polling
export const REFRESH_MS = 60_000;
/** "Data as of": the OLDEST successful load among the shown sources, so freshness is never overstated. */
export function dataAsOf(stamps: (Date | null)[]): Date | null {
  const t = stamps.filter((d): d is Date => d !== null).map((d) => d.getTime());
  return t.length ? new Date(Math.min(...t)) : null;
}

export interface RefreshInput { enabled: boolean; visible: boolean; busy: boolean; lastAt: number; now: number; intervalMs?: number }
/** Poll only when switched on, the tab is visible, nothing is in flight and the interval has elapsed. */
export function shouldAutoRefresh({ enabled, visible, busy, lastAt, now, intervalMs = REFRESH_MS }: RefreshInput): boolean {
  return enabled && visible && !busy && now - lastAt >= intervalMs;
}
