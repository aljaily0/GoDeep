import { describe, expect, it } from "vitest";
import {
  SOURCE_IDS, approvalFigures, blockState, buildAttention, coverage, dataAsOf, gateSources, journeyFigures, journeySteps,
  pendingApprovals, shouldAutoRefresh, summariseExecutions, taskCounts,
} from "../command-center";
import type { AttentionInput, SourceId, SourceSnapshot } from "../command-center";
import type { JourneySummary } from "../engineering-logic";
import type { AgentExecution, Approval, WorkflowOverview } from "../types";

// Test fixtures only (never used by production code).
const ap = (id: string, status: string, expires_at: string | null = null, requested_by = 1) =>
  ({ id, status, expires_at, requested_by } as unknown as Approval);
const ex = (id: number, status: string) => ({ id, status } as unknown as AgentExecution);
const jr = (task_id: number, stage: string) => ({ task_id, stage } as unknown as JourneySummary);
const ov = (counts: Record<string, number>, overdue_count = 0): WorkflowOverview => ({ workflow: "w", states: [], overdue_count, counts });
const now = new Date("2026-01-01T00:00:00Z");
const past = "2025-12-31T00:00:00Z", future = "2026-02-01T00:00:00Z";
const none: AttentionInput = { approvals: null, overview: null, journeys: null, executions: null, kill: null, integrity: null };

describe("command center permission gating", () => {
  it("allows nothing until permissions are ready", () => {
    for (const st of ["loading", "error"] as const) expect(Object.values(gateSources(st, () => true)).some(Boolean)).toBe(false);
  });
  it("opens only the sources of granted permissions", () => {
    const g = gateSources("ready", (p) => p === "agents.read");
    expect(SOURCE_IDS.filter((i) => g[i])).toEqual(["executions", "kill"]);
    expect(gateSources("ready", (p) => p === "audit.read").audit).toBe(true);
  });
  it("block states: permission first, then data, then error", () => {
    const err: SourceSnapshot = { status: "error", data: null };
    expect(blockState("loading", true, err)).toBe("permLoading");
    expect(blockState("error", true, err)).toBe("permError");
    expect(blockState("ready", false, { status: "ready", data: 1 })).toBe("forbidden");
    expect(blockState("ready", true, err)).toBe("error");
    expect(blockState("ready", true, { status: "idle", data: null })).toBe("loading");
    expect(blockState("ready", true, { status: "loading", data: 1 })).toBe("ready");
    expect(blockState("ready", true, { status: "error", data: 1 })).toBe("ready");
  });
  it("coverage separates loading, failed, stale and excluded", () => {
    const ids: SourceId[] = ["overview", "approvalSummary", "executions", "audit"];
    const gate = gateSources("ready", (p) => p !== "audit.read");
    const res = { overview: { status: "error", data: 1 }, approvalSummary: { status: "error", data: null },
      executions: { status: "loading", data: null }, audit: { status: "idle", data: null } } as unknown as Record<SourceId, SourceSnapshot>;
    expect(coverage(ids, gate, res)).toEqual({ loading: true, failed: ["approvalSummary"], stale: ["overview"], excluded: ["audit"] });
  });
});

describe("command center derivations", () => {
  it("pending approvals exclude decided and expired", () => {
    const r = pendingApprovals([ap("1", "pending"), ap("2", "granted"), ap("3", "pending", past), ap("4", "pending", future)], now);
    expect(r.map((a) => a.id)).toEqual(["1", "4"]);
  });
  it("approval count is the server summary, not the list length (D2)", () => {
    const summary = { counts: { pending: 900, granted: 5 } };
    const capped = { items: [ap("1", "pending"), ap("2", "pending", past)], truncated: true };
    expect(approvalFigures(summary, capped, 1, now)).toEqual({ count: 900, pastDeadline: 0, own: 0 });
    expect(approvalFigures(summary, null, 1, now)).toEqual({ count: 900, pastDeadline: 0, own: 0 });
    expect(approvalFigures(null, capped, 1, now)).toBeNull();
  });
  it("annotates the count from a complete list", () => {
    const list = { items: [ap("1", "pending", future, 7), ap("2", "pending", past, 7), ap("3", "pending", null, 8)], truncated: false };
    expect(approvalFigures({ counts: { pending: 3 } }, list, 7, now)).toEqual({ count: 3, pastDeadline: 1, own: 1 });
  });
  it("summarises executions", () => {
    expect(summariseExecutions([ex(1, "running"), ex(2, "failed"), ex(3, "blocked"), ex(4, "succeeded"), ex(5, "failed")]))
      .toEqual({ total: 5, running: 1, succeeded: 1, failed: 2, blocked: 1, attention: 3 });
    expect(summariseExecutions([]).total).toBe(0);
  });
  it("task counts use server totals and zero for missing states", () => {
    const r = taskCounts(ov({ pending: 1, completed: 3 }));
    expect(r.total).toBe(4);
    expect(r.items.map((i) => i.count)).toEqual([1, 0, 0, 3, 0]);
  });
  it("journeys: in progress excludes terminal stages but keeps unknown ones", () => {
    const f = journeyFigures([jr(1, "planning"), jr(2, "awaiting_review"), jr(3, "failed"), jr(4, "completed"), jr(5, "new_stage"), jr(6, "awaiting_approval")]);
    expect(f.inProgress.map((j) => j.task_id)).toEqual([1, 2, 5, 6]);
    expect([f.awaiting, f.failed]).toEqual([2, 1]);
  });
  it("journey steps follow the server stage and invent nothing", () => {
    expect(journeySteps("executing").map((s) => s.state)).toEqual(["done", "done", "current", "upcoming", "upcoming"]);
    expect(journeySteps("new_stage").every((s) => s.state === "upcoming")).toBe(true);
    expect(journeySteps("failed")[4].state).toBe("failed");
  });
});

describe("command center attention zone", () => {
  it("omits unknown and zero sources", () => {
    expect(buildAttention(none)).toEqual([]);
    expect(buildAttention({ ...none, approvals: { count: 0, pastDeadline: 0, own: 0 }, overview: ov({ pending: 0 }),
      executions: { summary: summariseExecutions([]), window: 100 }, journeys: { figures: journeyFigures([]), window: 25 },
      kill: { scope: "organization", organization_id: 1, active: false, global_active: null, persistence: "database" },
      integrity: { valid: true, checked: 1, first_invalid_seq: null } })).toEqual([]);
  });
  it("orders by severity and links to existing pages", () => {
    const items = buildAttention({
      approvals: { count: 3, pastDeadline: 1, own: 1 }, overview: ov({ pending: 2, approved: 1 }, 4),
      executions: { summary: summariseExecutions([ex(1, "failed")]), window: 100 },
      journeys: { figures: journeyFigures([jr(1, "failed"), jr(2, "awaiting_review")]), window: 25 },
      kill: { scope: "organization", organization_id: 1, active: false, global_active: true, persistence: "database" },
      integrity: { valid: false, checked: 5, first_invalid_seq: 4 },
    });
    expect(items.map((i) => i.id)).toEqual(["integrity", "kill", "executions", "journeysFailed", "approvals", "journeysAwaiting", "overdue", "tasksPending", "tasksApproved"]);
    expect(items.find((i) => i.id === "approvals")?.notes.map((n) => n.key)).toEqual(["CC_notePastDeadline", "CC_noteOwn"]);
    expect(items.every((i) => ["/enterprise/approvals", "/enterprise/tasks", "/enterprise/agents", "/enterprise/audit", "/enterprise/engineering"].includes(i.href))).toBe(true);
  });
});

describe("command center freshness and polling", () => {
  it("data-as-of is the oldest load", () => {
    expect(dataAsOf([null, new Date(2000), new Date(1000)])?.getTime()).toBe(1000);
    expect(dataAsOf([null])).toBeNull();
  });
  it("polls only when enabled, visible, idle and due", () => {
    const base = { enabled: true, visible: true, busy: false, lastAt: 0, now: 60_000 };
    expect(shouldAutoRefresh(base)).toBe(true);
    expect(shouldAutoRefresh({ ...base, now: 59_999 })).toBe(false);
    expect(shouldAutoRefresh({ ...base, visible: false })).toBe(false);
    expect(shouldAutoRefresh({ ...base, enabled: false })).toBe(false);
    expect(shouldAutoRefresh({ ...base, busy: true })).toBe(false);
  });
});
