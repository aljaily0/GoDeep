/**
 * Pure derivations for the Agents registry. IMPORTANT: the backend has no agent catalog/registry endpoint for /api/v1,
 * so "the registry" is DERIVED from the executions that were loaded. It lists agents that have run, nothing else, and
 * says nothing about their permissions or autonomy (the API does not report them).
 */
import type { AgentExecution } from "./types";

export interface AgentRow {
  agentId: string; latestVersion: string; versions: string[]; runs: number;
  succeeded: number; failed: number; blocked: number; running: number;
  awaitingApproval: number; lastRunAt: string | null; lastStatus: string | null;
}

const ts = (e: AgentExecution) => new Date(e.created_at).getTime() || 0;

/** An execution whose result exists but has not been approved yet (same condition the existing page uses to allow approval). */
export const awaitsResultApproval = (e: AgentExecution) => e.status === "succeeded" && !e.approved_at && !!e.result_digest;

export function buildRegistry(items: AgentExecution[]): AgentRow[] {
  const map = new Map<string, AgentExecution[]>();
  for (const e of items) { const l = map.get(e.agent_id); if (l) l.push(e); else map.set(e.agent_id, [e]); }
  const rows: AgentRow[] = [];
  for (const [agentId, list] of map) {
    const sorted = [...list].sort((a, b) => ts(b) - ts(a) || b.id - a.id);
    const c = (s: string) => list.filter((e) => e.status === s).length;
    rows.push({
      agentId, latestVersion: sorted[0].agent_version, versions: Array.from(new Set(sorted.map((e) => e.agent_version))),
      runs: list.length, succeeded: c("succeeded"), failed: c("failed"), blocked: c("blocked"), running: c("running"),
      awaitingApproval: list.filter(awaitsResultApproval).length, lastRunAt: sorted[0].created_at, lastStatus: sorted[0].status,
    });
  }
  // attention first (failed/blocked), then most recent activity
  return rows.sort((a, b) => (b.failed + b.blocked > 0 ? 1 : 0) - (a.failed + a.blocked > 0 ? 1 : 0) || (new Date(b.lastRunAt ?? 0).getTime() - new Date(a.lastRunAt ?? 0).getTime()) || a.agentId.localeCompare(b.agentId));
}

export function executionsOf(items: AgentExecution[], agentId: string): AgentExecution[] {
  return items.filter((e) => e.agent_id === agentId).sort((a, b) => ts(b) - ts(a) || b.id - a.id);
}

export function filterExecutions(items: AgentExecution[], status: string, query: string): AgentExecution[] {
  const q = query.trim().toLowerCase();
  return items.filter((e) => (!status || e.status === status) && (!q || [e.agent_id, String(e.id), `#${e.task_id}`, String(e.task_id), e.trace_id ?? ""].some((v) => v.toLowerCase().includes(q))));
}

/** Result-verification facts that really exist on an execution; `null` means "not reported". */
export function verificationOf(e: AgentExecution): { hasDigest: boolean; approved: boolean; approvalId: string | null } {
  return { hasDigest: !!e.result_digest, approved: !!e.approved_at, approvalId: e.approval_id };
}

export type KillState = "active" | "inactive" | "unknown";
export function killState(ks: { active: boolean } | null | undefined): KillState {
  if (!ks) return "unknown";
  return ks.active ? "active" : "inactive";
}

export const KILL_REASON_MIN = 3, KILL_REASON_MAX = 500;
export type ReasonCheck = "ok" | "short" | "long";
/** Backend: reason is 3..500 chars. We validate (and send) the trimmed text, which is always accepted when it passes here. */
export function checkKillReason(raw: string): ReasonCheck {
  const n = raw.trim().length;
  return n < KILL_REASON_MIN ? "short" : n > KILL_REASON_MAX ? "long" : "ok";
}
/** PUT /api/v1/organizations/{org}/agent-kill-switch body. */
export function killChangeBody(active: boolean, reason: string): { active: boolean; reason: string } {
  return { active, reason: reason.trim() };
}
