/** Pure derivations for the Command Center. Inputs are real API payloads; nothing here invents data. */
import type { AgentExecution, Approval, AuditVerifyResult, WorkflowOverview } from "./types";

/** Pending = status pending and not past its expiry. Oldest first, as the backend returns them (created asc). */
export function pendingApprovals(items: Approval[], now: Date = new Date()): Approval[] {
  return items.filter((a) => a.status === "pending" && (!a.expires_at || new Date(a.expires_at).getTime() > now.getTime()));
}

export interface ExecutionSummary { total: number; running: number; succeeded: number; failed: number; blocked: number; attention: number }
export function summariseExecutions(items: AgentExecution[]): ExecutionSummary {
  const c = (st: string) => items.filter((e) => e.status === st).length;
  const failed = c("failed"), blocked = c("blocked");
  return { total: items.length, running: c("running"), succeeded: c("succeeded"), failed, blocked, attention: failed + blocked };
}

export const TASK_ORDER = ["pending", "approved", "in_progress", "completed", "rejected"] as const;
export interface TaskBar { status: string; count: number; pct: number }
/** Bars are proportional to the true server total; pct is 0 when the total is 0. */
export function taskBars(o: WorkflowOverview): { bars: TaskBar[]; total: number } {
  const total = TASK_ORDER.reduce((n, s) => n + (o.counts[s] ?? 0), 0);
  return { total, bars: TASK_ORDER.map((status) => ({ status, count: o.counts[status] ?? 0, pct: total ? Math.round(((o.counts[status] ?? 0) / total) * 100) : 0 })) };
}

export type Severity = "critical" | "warning";
export interface AttentionItem { id: string; severity: Severity; count: number | null; labelKey: string; href: string; params?: Record<string, number> }
export interface AttentionInput {
  approvals: number | null; approvalsTruncated?: boolean; failedExecutions: number | null; executionWindow: number;
  overdue: number | null; killSwitchActive: boolean | null; integrity: AuditVerifyResult | null;
}
/** Items that need a human, most severe first. Unknown (null) inputs are simply absent - never guessed. */
export function buildAttention(i: AttentionInput): AttentionItem[] {
  const out: AttentionItem[] = [];
  if (i.integrity && !i.integrity.valid) out.push({ id: "integrity", severity: "critical", count: null, labelKey: "cc_attnIntegrity", href: "/enterprise/audit" });
  if (i.killSwitchActive) out.push({ id: "kill", severity: "critical", count: null, labelKey: "cc_attnKill", href: "/enterprise/agents" });
  if (i.failedExecutions) out.push({ id: "failed", severity: "critical", count: i.failedExecutions, labelKey: "cc_attnFailed", href: "/enterprise/agents", params: { n: i.executionWindow } });
  if (i.approvals) out.push({ id: "approvals", severity: "warning", count: i.approvals, labelKey: "cc_attnApprovals", href: "/enterprise/approvals" });
  if (i.overdue) out.push({ id: "overdue", severity: "warning", count: i.overdue, labelKey: "cc_attnOverdue", href: "/enterprise/tasks" });
  return out;
}
