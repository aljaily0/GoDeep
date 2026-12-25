import { describe, expect, it } from "vitest";
import { approvalSteps, approvalTone, consumeGate, decisionGate, isSelfRequest, requestReserved, segmentCount, serverStatusFor, timeLeft } from "../approvals-logic";
import { PHASES, phaseSteps, phaseStepsForStage, searchJourneys, stageEvidenceTab, STAGES } from "../engineering-logic";
import { JR_AR, JR_EN } from "../i18n-journey";
import { isEngineeringTask, journeyStateKey, matchingStatus, statusCount, taskEntries, taskJourneySteps, taskStatusTone, transitionBlock } from "../tasks-logic";
import type { TaskLifecycleEvent } from "../tasks-logic";
import type { Approval, Task } from "../types";
import { STEP_STATE_KEYS } from "../../_journey/model";

// Test fixtures only.
const at = (d: number) => new Date(2026, 0, d, 12).toISOString();
const now = new Date(2026, 0, 10, 12);
const ev = (seq: number, operation: string, from_status: string | null, to_status: string, o: Partial<TaskLifecycleEvent> = {}): TaskLifecycleEvent =>
  ({ seq, operation, from_status, to_status, occurred_at: at(seq), actor_user_id: 3, actor_kind: "user", reason: "", details: {}, ...o });
const tk = (status: string, o: Partial<Task> = {}) => ({ id: 1, status, assigned_to: null, ...o } as unknown as Task);
const ap = (o: Partial<Approval> = {}) => ({ id: "a", status: "pending", operation: "x.run", requested_by: 1, created_at: at(1), expires_at: at(20), decided_at: null, consumed_at: null, ...o } as unknown as Approval);
const states = (s: { state: string }[]) => s.map((x) => x.state);

describe("task journey", () => {
  it("maps the status onto the four stages with recorded times only", () => {
    expect(states(taskJourneySteps("pending"))).toEqual(["blocked", "upcoming", "upcoming", "upcoming"]);
    const steps = taskJourneySteps("in_progress", [ev(1, "created", null, "pending"), ev(2, "approved", "pending", "approved"), ev(3, "started", "approved", "in_progress")]);
    expect(states(steps)).toEqual(["done", "done", "current", "upcoming"]);
    expect(steps.map((s) => s.at)).toEqual([at(1), at(2), at(3), null]);
    expect(states(taskJourneySteps("completed"))).toEqual(["done", "done", "done", "done"]);
  });
  it("marks a rejected task where the record says it stopped, and claims nothing without a record", () => {
    expect(states(taskJourneySteps("rejected", [ev(1, "created", null, "pending"), ev(2, "approved", "pending", "approved"), ev(3, "cancelled", "approved", "rejected")])))
      .toEqual(["done", "failed", "upcoming", "upcoming"]);
    expect(states(taskJourneySteps("rejected"))).toEqual(["upcoming", "upcoming", "upcoming", "upcoming"]);
    expect(states(taskJourneySteps("weird"))).toEqual(["upcoming", "upcoming", "upcoming", "upcoming"]);
  });
  it("lists entries in sequence order with safe facts", () => {
    const e = taskEntries([ev(2, "content_changed", "approved", "pending", { reason: "edit" }), ev(1, "created", null, "pending", { details: { code: "x", secret: "no" } })]);
    expect(e.map((x) => x.titleKey)).toEqual(["ENG_ev_created", "JR_ev_content_changed"]);
    expect(e[0].facts).toEqual([{ labelKey: "ENG_fact_code", value: "x" }]);
    expect(e[1]).toMatchObject({ by: 3, reason: "edit" });
  });
  it("offers a transition only when the backend would accept it", () => {
    const who = { meId: 5, role: "operator", canUpdate: true };
    expect(transitionBlock(tk("pending"), who)).toBe("none");
    expect(transitionBlock(tk("approved"), who)).toBeNull();
    expect(transitionBlock(tk("approved", { assigned_to: 5 }), who)).toBeNull();
    expect(transitionBlock(tk("approved", { assigned_to: 6 }), who)).toBe("assignedOther");
    expect(transitionBlock(tk("approved", { assigned_to: 6 }), { ...who, role: "manager" })).toBeNull();
    expect(transitionBlock(tk("approved"), { ...who, canUpdate: false })).toBe("noRight");
    expect(transitionBlock(tk("approved"), { ...who, engineering: true })).toBe("engineering");
    expect(isEngineeringTask([{ operation: "created" }])).toBe(false);
    expect(isEngineeringTask([{ operation: "plan_approved" }])).toBe(true);
  });
  it("status counts, filtering and tones", () => {
    expect(statusCount("pending", { pending: 900 }, { pending: 100 }, false)).toBe(900);
    expect(statusCount("approved", { pending: 900 }, {}, false)).toBe(0);
    expect(statusCount("pending", null, { pending: 100 }, false)).toBeUndefined();
    expect(statusCount("pending", null, { pending: 2 }, true)).toBe(2);
    expect(matchingStatus([tk("approved"), tk("in_progress")], "approved").length).toBe(1);
    expect(matchingStatus([tk("approved"), tk("in_progress")], "").length).toBe(2);
    expect(["pending", "approved", "completed", "rejected", "?"].map(taskStatusTone)).toEqual(["warning", "info", "success", "error", "neutral"]);
    expect(journeyStateKey("rejected", "EXPIRED")).toBe("JR_js_EXPIRED");
    expect(journeyStateKey("approved", "APPROVED")).toBeNull();
    expect(journeyStateKey("approved", undefined)).toBeNull();
  });
});

describe("approval journey", () => {
  it("never enables a decision the backend refuses", () => {
    expect(isSelfRequest(ap(), 1)).toBe(true);
    expect(isSelfRequest(ap(), null)).toBe(false);
    expect(decisionGate(ap(), 1, true, now)).toBe("own");
    expect(decisionGate(ap(), 2, false, now)).toBe("noRight");
    expect(decisionGate(ap({ operation: "engineering.plan.approve" }), 2, true, now)).toBe("reserved");
    expect(decisionGate(ap({ expires_at: at(9) }), 2, true, now)).toBe("expired");
    expect(decisionGate(ap({ expires_at: null }), 2, true, now)).toBe("expired");
    expect(decisionGate(ap(), 2, true, now)).toBeNull();
    expect(requestReserved(" engineering.plan")).toBe(true);
    expect(requestReserved("agent.result.approve")).toBe(false);
  });
  it("gates single use", () => {
    const g = ap({ status: "granted" });
    expect(consumeGate(g, true, now)).toBeNull();
    expect(consumeGate(g, false, now)).toBe("noRight");
    expect(consumeGate(ap(), true, now)).toBe("notUsable");
    expect(consumeGate(ap({ status: "granted", consumed_at: at(2) }), true, now)).toBe("notUsable");
    expect(consumeGate(ap({ status: "granted", operation: "agent.result.approve" }), true, now)).toBe("reserved");
    expect(consumeGate(ap({ status: "granted", expires_at: at(9) }), true, now)).toBe("expired");
  });
  it("queries the server by stored status and only shows exact counts", () => {
    expect(["", "pending", "expired", "granted", "consumed", "rejected"].map(serverStatusFor)).toEqual(["", "pending", "pending", "granted", "granted", "rejected"]);
    const loaded = { pending: 3, expired: 1, granted: 0, consumed: 0, rejected: 0, other: 0 };
    const summary = { counts: { pending: 700, rejected: 4 }, total: 704 };
    expect(segmentCount("", "pending", false, loaded, summary)).toBe(704);
    expect(segmentCount("rejected", "pending", false, loaded, summary)).toBe(4);
    expect(segmentCount("pending", "pending", true, loaded, summary)).toBe(3);
    expect(segmentCount("expired", "pending", true, loaded, summary)).toBe(1);
    expect(segmentCount("pending", "pending", false, loaded, summary)).toBeUndefined();
    expect(segmentCount("granted", "pending", true, loaded, summary)).toBeUndefined();
    expect(segmentCount("", "", true, loaded, null)).toBe(4);
  });
  it("deadline and steps come from the record", () => {
    expect(timeLeft(ap(), now)).toMatchObject({ passed: false, unit: "d", n: 10 });
    expect(timeLeft(ap({ expires_at: at(9) }), now)).toMatchObject({ passed: true, unit: "d", n: 1 });
    expect(timeLeft(ap({ expires_at: null }), now)).toBeNull();
    expect(states(approvalSteps(ap(), now))).toEqual(["done", "blocked", "upcoming"]);
    expect(states(approvalSteps(ap({ expires_at: at(9) }), now))).toEqual(["done", "failed", "upcoming"]);
    expect(states(approvalSteps(ap({ status: "granted", decided_at: at(2) }), now))).toEqual(["done", "done", "current"]);
    expect(states(approvalSteps(ap({ status: "granted", consumed_at: at(3) }), now))).toEqual(["done", "done", "done"]);
    expect(states(approvalSteps(ap({ status: "rejected" }), now))).toEqual(["done", "failed", "upcoming"]);
    expect(approvalTone("pending")).toBe("warning");
    expect(approvalTone("expired")).toBe("neutral");
  });
});

describe("engineering phases", () => {
  it("summarises backend stage statuses", () => {
    expect(states(phaseSteps([{ key: "request_created", status: "done", at: null }, { key: "awaiting_approval", status: "current", at: null }])))
      .toEqual(["done", "blocked", "upcoming", "upcoming", "upcoming"]);
    expect(states(phaseSteps([{ key: "executing", status: "failed", at: null }, { key: "failed", status: "current", at: null }])))
      .toEqual(["upcoming", "upcoming", "failed", "upcoming", "failed"]);
    expect(states(phaseSteps([{ key: "completed", status: "current", at: null }, { key: "brand_new", status: "current", at: null }])))
      .toEqual(["upcoming", "upcoming", "upcoming", "upcoming", "done"]);
  });
  it("summarises a list row without guessing where a closed task stopped", () => {
    expect(states(phaseStepsForStage("executing"))).toEqual(["done", "done", "current", "upcoming", "upcoming"]);
    expect(states(phaseStepsForStage("awaiting_review"))).toEqual(["done", "done", "done", "blocked", "upcoming"]);
    expect(states(phaseStepsForStage("failed"))).toEqual(["upcoming", "upcoming", "upcoming", "upcoming", "failed"]);
    expect(states(phaseStepsForStage("completed"))).toEqual(["done", "done", "done", "done", "done"]);
    expect(states(phaseStepsForStage("brand_new"))).toEqual(PHASES.map(() => "upcoming"));
  });
  it("links stages to evidence and searches loaded rows", () => {
    expect(stageEvidenceTab("awaiting_review")).toBe("changes");
    expect(stageEvidenceTab("request_created")).toBeNull();
    const rows = [{ task_id: 7, title: "Fix login", repository: { id: 1, name: "web" } }, { task_id: 8, title: "Docs", repository: null }];
    expect(searchJourneys(rows, "#7").map((r) => r.task_id)).toEqual([7]);
    expect(searchJourneys(rows, "WEB").map((r) => r.task_id)).toEqual([7]);
    expect(searchJourneys(rows, " ").length).toBe(2);
    expect(STAGES.length).toBeGreaterThan(0);
  });
});

describe("journey dictionary", () => {
  it("has the same non-empty JR_ keys in Arabic and English", () => {
    expect(Object.keys(JR_AR).sort()).toEqual(Object.keys(JR_EN).sort());
    for (const d of [JR_AR, JR_EN]) for (const [k, v] of Object.entries(d)) { expect(k.startsWith("JR_")).toBe(true); expect(v).not.toBe(""); }
  });
  it("covers every key the model builds", () => {
    const keys = [...Object.values(STEP_STATE_KEYS), ...PHASES.map((p) => `JR_phase_${p}`),
      ...["ANALYZING", "PLANNING", "AWAITING_APPROVAL", "VERIFYING", "FAILED", "CANCELLED", "EXPIRED"].map((s) => `JR_js_${s}`),
      ...["d", "h", "m", "now"].flatMap((u) => [`JR_ap_left_${u}`, `JR_ap_past_${u}`])];
    for (const k of keys) expect(JR_EN[k], k).toBeTruthy();
  });
});
