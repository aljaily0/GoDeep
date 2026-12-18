import { describe, expect, it } from "vitest";
import { buildAttention, pendingApprovals, summariseExecutions, taskBars } from "../command-center";
import type { AgentExecution, Approval, WorkflowOverview } from "../types";

// Test fixtures only (never used by production code).
const ap = (id: string, status: string, expires_at: string | null = null) => ({ id, status, expires_at } as unknown as Approval);
const ex = (id: number, status: string) => ({ id, status } as unknown as AgentExecution);
const now = new Date("2026-01-01T00:00:00Z");

describe("command center derivations", () => {
  it("pending approvals exclude decided and expired", () => {
    const r = pendingApprovals([ap("1", "pending"), ap("2", "granted"), ap("3", "pending", "2025-12-31T00:00:00Z"), ap("4", "pending", "2026-02-01T00:00:00Z")], now);
    expect(r.map((a) => a.id)).toEqual(["1", "4"]);
  });
  it("summarises executions", () => {
    expect(summariseExecutions([ex(1, "running"), ex(2, "failed"), ex(3, "blocked"), ex(4, "succeeded"), ex(5, "failed")]))
      .toEqual({ total: 5, running: 1, succeeded: 1, failed: 2, blocked: 1, attention: 3 });
    expect(summariseExecutions([]).total).toBe(0);
  });
  it("task bars use the true total, handle zero and missing states", () => {
    const o: WorkflowOverview = { workflow: "w", states: [], overdue_count: 0, counts: { pending: 1, completed: 3 } };
    const { bars, total } = taskBars(o);
    expect(total).toBe(4);
    expect(bars.find((b) => b.status === "completed")).toMatchObject({ count: 3, pct: 75 });
    expect(bars.find((b) => b.status === "rejected")).toMatchObject({ count: 0, pct: 0 });
    expect(taskBars({ ...o, counts: {} }).bars.every((b) => b.pct === 0)).toBe(true);
  });
  it("attention list is severity-ordered and omits unknown/zero sources", () => {
    const base = { approvals: null, failedExecutions: null, executionWindow: 100, overdue: null, killSwitchActive: null, integrity: null };
    expect(buildAttention(base)).toEqual([]);
    expect(buildAttention({ ...base, approvals: 0, overdue: 0, failedExecutions: 0, killSwitchActive: false })).toEqual([]);
    const items = buildAttention({ ...base, approvals: 3, overdue: 2, failedExecutions: 1, killSwitchActive: true,
      integrity: { valid: false, checked: 5, first_invalid_seq: 4 } });
    expect(items.map((i) => i.id)).toEqual(["integrity", "kill", "failed", "approvals", "overdue"]);
    expect(items.filter((i) => i.severity === "critical").length).toBe(3);
  });
});
