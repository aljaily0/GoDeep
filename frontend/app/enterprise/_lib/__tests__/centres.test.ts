import { describe, expect, it } from "vitest";
import { buildRegistry, executionsOf, filterExecutions, killState } from "../agents-logic";
import { APPROVAL_STATES, approvalState, buildQueue, countByState, decisionBlock, filterApprovals, lifecycle } from "../approvals-logic";
import { NO_AUDIT_FILTERS, activeFilterCount, auditOptions, auditTone, categoryOf, filterAudit, groupByDay } from "../audit-logic";
import { DICTS } from "../i18n";
import { NO_TASK_FILTERS, countByStatus, filterTasks, groupByLane, isOverdue, nextAction, sortTasks } from "../tasks-logic";
import { ageParts, clockTime, dayKey, stamp } from "../time";
import type { AgentExecution, Approval, AuditEvent, Task } from "../types";

// Test fixtures only (never used by production code). Local-time constructors keep day grouping timezone-independent.
const L = (y: number, mo: number, d: number, h = 12, mi = 0, s = 0) => new Date(y, mo - 1, d, h, mi, s).toISOString();
const now = new Date(2026, 0, 10, 12, 0, 0);
const ap = (id: string, status: string, o: Partial<Approval> = {}) => ({ id, status, operation: "op." + id, target_type: "t", target_id: id, requested_by: 1, created_at: L(2026, 1, 1), expires_at: L(2026, 2, 1), decided_at: null, consumed_at: null, ...o } as unknown as Approval);
const ev = (id: number, action: string, o: Partial<AuditEvent> = {}) => ({ id, seq: id, action, actor_user_id: 1, target_type: null, target_id: null, correlation_id: null, occurred_at: L(2026, 1, 5, 10), ...o } as unknown as AuditEvent);
const tk = (id: number, status: string, o: Partial<Task> = {}) => ({ id, title: "Task " + id, description: "", status, priority: "medium", assigned_to: null, due_at: null, ...o } as unknown as Task);
const ex = (id: number, agent: string, status: string, o: Partial<AgentExecution> = {}) => ({ id, agent_id: agent, agent_version: "0.1.0", status, task_id: id, trace_id: null, result_digest: null, approved_at: null, created_at: L(2026, 1, id), ...o } as unknown as AgentExecution);

describe("approvals", () => {
  it("derives state from status, consumption and expiry", () => {
    expect(approvalState(ap("a", "pending"), now)).toBe("pending");
    expect(approvalState(ap("a", "pending", { expires_at: L(2026, 1, 9) }), now)).toBe("expired");
    expect(approvalState(ap("a", "granted"), now)).toBe("granted");
    expect(approvalState(ap("a", "granted", { consumed_at: L(2026, 1, 2) }), now)).toBe("consumed");
    expect(approvalState(ap("a", "rejected"), now)).toBe("rejected");
    expect(approvalState(ap("a", "weird"), now)).toBe("other");
  });
  it("queue: pending oldest first, then granted unused, then closed newest first", () => {
    const items = [
      ap("closed-old", "rejected", { decided_at: L(2026, 1, 2) }), ap("p-new", "pending", { created_at: L(2026, 1, 8) }),
      ap("g", "granted", { decided_at: L(2026, 1, 4) }), ap("p-old", "pending", { created_at: L(2026, 1, 3) }),
      ap("closed-new", "rejected", { decided_at: L(2026, 1, 6) }), ap("exp", "pending", { expires_at: L(2026, 1, 9), decided_at: null, created_at: L(2026, 1, 1) }),
    ];
    const q = buildQueue(items, now);
    expect(q.needsDecision.map((a) => a.id)).toEqual(["p-old", "p-new"]);
    expect(q.awaitingUse.map((a) => a.id)).toEqual(["g"]);
    // closed: newest decision first; an expired request has no decision, so its creation time is used
    expect(q.closed.map((a) => a.id)).toEqual(["closed-new", "closed-old", "exp"]);
  });
  it("counts, filters and searches", () => {
    const items = [ap("1", "pending"), ap("2", "granted"), ap("3", "rejected")];
    expect(countByState(items, now)).toMatchObject({ pending: 1, granted: 1, rejected: 1, expired: 0 });
    expect(APPROVAL_STATES).toContain("consumed");
    expect(filterApprovals(items, "granted", "", now).map((a) => a.id)).toEqual(["2"]);
    expect(filterApprovals(items, "", "OP.3", now).map((a) => a.id)).toEqual(["3"]);
    expect(filterApprovals(items, "", "#1", now).length).toBe(3);
  });
  it("explains why a decision is blocked (own request first, then missing right)", () => {
    expect(decisionBlock(ap("1", "pending", { requested_by: 7 }), 7, true)).toBe("own");
    expect(decisionBlock(ap("1", "pending", { requested_by: 7 }), 8, false)).toBe("noRight");
    expect(decisionBlock(ap("1", "pending", { requested_by: 7 }), 8, true)).toBeNull();
  });
  it("lifecycle only contains steps the data supports", () => {
    expect(lifecycle(ap("1", "pending"), now).map((s) => s.key)).toEqual(["requested", "decision", "expiry"]);
    const granted = lifecycle(ap("1", "granted", { decided_at: L(2026, 1, 2), decided_by: 2 } as Partial<Approval>), now);
    expect(granted.map((s) => s.key)).toEqual(["requested", "decision", "consumed"]);
    expect(granted[2].tone).toBe("wait");
  });
});

describe("audit", () => {
  const items = [
    ev(4, "approval.granted", { actor_user_id: 2, target_type: "approval", target_id: "abc", occurred_at: L(2026, 1, 6, 9) }),
    ev(3, "authz.allow", { target_type: "permission", target_id: "tasks.read", occurred_at: L(2026, 1, 6, 8) }),
    ev(2, "task.created", { actor_user_id: null, target_type: "task", target_id: "5", occurred_at: L(2026, 1, 5, 23) }),
    ev(1, "task.started", { correlation_id: "corr-9", occurred_at: L(2026, 1, 5, 1) }),
  ];
  it("category, options and filters", () => {
    expect(categoryOf("task.created")).toBe("task"); expect(categoryOf("plain")).toBe("plain");
    const o = auditOptions(items);
    expect(o.categories).toEqual(["approval", "authz", "task"]); expect(o.actors).toEqual(["1", "2", "system"]);
    expect(filterAudit(items, { ...NO_AUDIT_FILTERS, category: "task" }).map((e) => e.seq)).toEqual([2, 1]);
    expect(filterAudit(items, { ...NO_AUDIT_FILTERS, actor: "system" }).map((e) => e.seq)).toEqual([2]);
    expect(filterAudit(items, { ...NO_AUDIT_FILTERS, resource: "permission" }).map((e) => e.seq)).toEqual([3]);
    expect(filterAudit(items, { ...NO_AUDIT_FILTERS, query: "CORR-9" }).map((e) => e.seq)).toEqual([1]);
    expect(filterAudit(items, { ...NO_AUDIT_FILTERS, query: "abc", category: "approval" }).map((e) => e.seq)).toEqual([4]);
    expect(activeFilterCount({ ...NO_AUDIT_FILTERS, category: "x", query: " " })).toBe(1);
  });
  it("groups by local day, preserving newest-first order", () => {
    const g = groupByDay(items);
    expect(g.map((d) => d.key)).toEqual(["2026-01-06", "2026-01-05"]);
    expect(g[0].items.map((e) => e.seq)).toEqual([4, 3]); expect(g[1].items.map((e) => e.seq)).toEqual([2, 1]);
  });
  it("tones", () => {
    expect(auditTone("approval.self_decision_denied")).toBe("error"); expect(auditTone("agent.kill_switch.changed")).toBe("warning");
    expect(auditTone("approval.granted")).toBe("success"); expect(auditTone("authz.allow")).toBe("neutral");
  });
});

describe("time helpers", () => {
  it("are digits-only and LTR-safe", () => {
    expect(dayKey(L(2026, 3, 4, 5))).toBe("2026-03-04"); expect(clockTime(L(2026, 3, 4, 5, 6, 7))).toBe("05:06:07");
    expect(stamp(L(2026, 3, 4, 5, 6, 7))).toBe("2026-03-04 05:06:07"); expect(dayKey("nope")).toBe(""); expect(stamp(null)).toBe("");
  });
  it("age", () => {
    expect(ageParts(L(2026, 1, 7), now)).toEqual({ unit: "d", n: 3 }); expect(ageParts(L(2026, 1, 10, 9), now)).toEqual({ unit: "h", n: 3 });
    expect(ageParts(L(2026, 1, 10, 11, 48), now)).toEqual({ unit: "m", n: 12 }); expect(ageParts(L(2026, 1, 10, 12), now)).toEqual({ unit: "now", n: 0 });
  });
});

describe("tasks board", () => {
  const items = [
    tk(1, "pending", { priority: "low" }), tk(2, "approved", { priority: "urgent", due_at: L(2026, 1, 9) }), tk(3, "approved", { priority: "urgent", due_at: L(2026, 1, 12) }),
    tk(4, "in_progress", { assigned_to: 9, due_at: L(2026, 1, 1) }), tk(5, "completed", { due_at: L(2026, 1, 1) }), tk(6, "weird"), tk(7, "approved", { priority: "high" }),
  ];
  it("always yields every lane in workflow order and keeps unknown statuses visible", () => {
    const g = groupByLane(items);
    expect(g.lanes.map((l) => l.lane)).toEqual(["pending", "approved", "in_progress", "completed", "rejected"]);
    expect(g.lanes.find((l) => l.lane === "rejected")!.items).toEqual([]);
    expect(g.other.map((t) => t.id)).toEqual([6]);
  });
  it("sorts by priority, then earliest due, then newest", () => {
    expect(sortTasks(items.filter((t) => t.status === "approved")).map((t) => t.id)).toEqual([2, 3, 7]);
  });
  it("overdue ignores finished tasks; filters combine", () => {
    expect(isOverdue(items[1], now)).toBe(true); expect(isOverdue(items[2], now)).toBe(false); expect(isOverdue(items[4], now)).toBe(false);
    expect(filterTasks(items, { ...NO_TASK_FILTERS, overdueOnly: true }, 9, now).map((t) => t.id)).toEqual([2, 4]);
    expect(filterTasks(items, { ...NO_TASK_FILTERS, mineOnly: true }, 9, now).map((t) => t.id)).toEqual([4]);
    expect(filterTasks(items, { ...NO_TASK_FILTERS, priority: "urgent", query: "task 3" }, null, now).map((t) => t.id)).toEqual([3]);
    expect(countByStatus(items)).toMatchObject({ approved: 3, pending: 1 });
  });
  it("offers only the two real transitions", () => {
    expect(nextAction(tk(1, "approved"))).toBe("start"); expect(nextAction(tk(1, "in_progress"))).toBe("complete");
    expect(nextAction(tk(1, "pending"))).toBeNull(); expect(nextAction(tk(1, "completed"))).toBeNull();
  });
});

describe("agents registry", () => {
  const items = [ex(3, "a", "succeeded", { result_digest: "sha256:x" }), ex(2, "b", "failed"), ex(1, "a", "blocked", { agent_version: "0.0.9" })];
  it("is derived from executions: counts, versions, attention first", () => {
    const r = buildRegistry(items);
    expect(r.map((x) => x.agentId)).toEqual(["a", "b"]);
    expect(r[0]).toMatchObject({ runs: 2, succeeded: 1, blocked: 1, awaitingApproval: 1, latestVersion: "0.1.0" });
    expect(r[0].versions.sort()).toEqual(["0.0.9", "0.1.0"]);
    expect(buildRegistry([])).toEqual([]);
  });
  it("history, filter, kill state", () => {
    expect(executionsOf(items, "a").map((e) => e.id)).toEqual([3, 1]);
    expect(filterExecutions(items, "failed", "").map((e) => e.id)).toEqual([2]);
    expect(filterExecutions(items, "", "#3").map((e) => e.id)).toEqual([3]);
    expect(killState(null)).toBe("unknown"); expect(killState({ active: true })).toBe("active"); expect(killState({ active: false })).toBe("inactive");
  });
});

describe("i18n for the new centres", () => {
  it("ar and en carry the same keys and no empty strings", () => {
    const a = Object.keys(DICTS.ar), e = Object.keys(DICTS.en);
    expect(a.filter((k) => !e.includes(k))).toEqual([]); expect(e.filter((k) => !a.includes(k))).toEqual([]);
    expect(Object.entries(DICTS.en).filter(([, v]) => v === "")).toEqual([]);
  });
  it("Arabic strings that embed a #id isolate it (LRI/PDI) so it never reverses", () => {
    for (const k of ["ap_requestedByN", "ap_decidedByN", "ap_byN"]) expect(DICTS.ar[k]).toContain("\u2066#{n}\u2069");
  });
});
