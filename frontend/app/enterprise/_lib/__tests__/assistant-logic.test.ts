import { readFileSync, readdirSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import {
  ACT_IDLE, ACT_KINDS, ASK_IDLE, HISTORY_CAP, actReducer, addHistory, askReducer, availability, buildBatchRequest, buildEngineeringRequest, buildTaskRequest,
  canPrepare, classifyProblem, describeProblem, mapActOutcome, mapPlanPreview, planPreviewRequest, validGoal,
} from "../../_assistant/logic";
import type { ActState, AskState, HistoryEntry } from "../../_assistant/logic";
import type { PreparedQuery, QueryResult } from "../ai-governance-logic";
import { DICTS } from "../i18n";
import { AST_AR, AST_EN } from "../i18n-assistant";

const can = (...have: string[]) => (p: string) => have.includes(p);
const draft = { category: "standards", query: "what is RFC 9457" };
const prep = { confirmation_id: "c", outbound_query: draft.query } as PreparedQuery;

describe("availability by permission", () => {
  it("requires exactly the backend permission and names what is missing", () => {
    expect(availability("ask", "ready", can("tasks.update"))).toEqual({ state: "ok", missing: [] });
    expect(availability("ask", "ready", can("tasks.read"))).toEqual({ state: "denied", missing: ["tasks.update"] });
    expect(availability("plan", "ready", can("tasks.update"))).toEqual({ state: "denied", missing: ["tasks.create"] });
    expect(availability("task", "ready", can("tasks.create")).state).toBe("ok");
    expect(availability("engineering", "ready", can("tasks.create"))).toEqual({ state: "denied", missing: ["software.read"] });
    expect(availability("batch", "ready", can("tasks.create"))).toEqual({ state: "denied", missing: ["tasks.manage"] });
  });
  it("fails closed while loading or when permissions could not be read", () => {
    expect(availability("ask", "loading", () => true).state).toBe("checking");
    expect(availability("ask", "error", () => true).state).toBe("unverified");
  });
});

describe("problems", () => {
  it("separates refusals, the emergency stop, disabled services and input errors", () => {
    expect(classifyProblem(403, "egress_denied")).toBe("denied");
    expect(classifyProblem(403, "ai_not_authorized")).toBe("denied");
    expect(classifyProblem(503, "kill_switch_active")).toBe("stopped");
    expect(classifyProblem(409, "kill_switch_active")).toBe("stopped");
    expect(classifyProblem(503, "external_egress_disabled")).toBe("unavailable");
    expect(classifyProblem(503, "engineering_agent_disabled")).toBe("unavailable");
    expect(classifyProblem(429, "budget_exceeded")).toBe("budget");
    expect(classifyProblem(429, "rate_limited")).toBe("rate");
    expect(classifyProblem(403, "permission_denied")).toBe("forbidden");
    expect(classifyProblem(422)).toBe("invalid");
    expect(classifyProblem(0)).toBe("network");
    expect(classifyProblem(502, "provider_error")).toBe("error");
  });
  it("keeps the server's detail, code, reasons and correlation id", () => {
    expect(describeProblem({ status: 403, code: "egress_denied", detail: "refused", reasons: ["sensitive_content_detected"], correlationId: "x" }))
      .toEqual({ kind: "denied", code: "egress_denied", detail: "refused", reasons: ["sensitive_content_detected"], correlationId: "x" });
    expect(describeProblem({ status: 500 }).detail).toBe("HTTP 500");
  });
});

describe("ASK: prepare then explicit confirm", () => {
  const prepared = () => askReducer(askReducer(ASK_IDLE, { type: "prepare", draft }), { type: "prepared", prep });
  it("cannot send without a prepared confirmation and drops the single-use id on send", () => {
    expect(askReducer(ASK_IDLE, { type: "send" })).toBe(ASK_IDLE);
    const p = prepared();
    expect(p.step).toBe("prepared");
    const sending = askReducer(p, { type: "send" });
    expect(sending.step).toBe("sending");
    expect("prep" in sending).toBe(false);
    expect(askReducer(sending, { type: "send" })).toBe(sending);
    expect(askReducer(sending, { type: "answered", result: { decision: "allowed" } as QueryResult }).step).toBe("answered");
  });
  it("discards the confirmation on edit", () => { expect(askReducer(prepared(), { type: "edit" })).toEqual(ASK_IDLE); });
  it("never offers refused content again, at prepare or at confirm", () => {
    const sending = askReducer(prepared(), { type: "send" });
    for (const s of [askReducer(ASK_IDLE, { type: "prepare", draft }), sending] as AskState[]) {
      const failed = askReducer(s, { type: "failed", code: "egress_denied" });
      expect(failed.step).toBe("edit");
      expect(canPrepare(failed, draft)).toBe(false);
      expect(canPrepare(askReducer(failed, { type: "edit" }), draft)).toBe(false);
      expect(canPrepare(failed, { ...draft, query: "another public question" })).toBe(true);
    }
  });
  it("allows preparing again after an expired confirmation or a transient failure", () => {
    for (const code of ["confirmation_invalid", "rate_limited", undefined])
      expect(canPrepare(askReducer(askReducer(prepared(), { type: "send" }), { type: "failed", code }), draft)).toBe(true);
  });
  it("validates category and query", () => {
    expect(canPrepare(ASK_IDLE, { category: "", query: "x" })).toBe(false);
    expect(canPrepare(ASK_IDLE, { category: "standards", query: "  " })).toBe(false);
  });
});

describe("PLAN: read-only preview", () => {
  it("uses the preview route, never planning/generate", () => {
    expect(planPreviewRequest(7, "  grow sales ")).toEqual({ path: "/api/companies/7/ai-ceo/plans/preview", body: { goal: "grow sales" } });
    expect(validGoal("abcd")).toBe(false);
    expect(validGoal("abcde")).toBe(true);
  });
  it("reports the local fallback with the server's reason", () => {
    const v = mapPlanPreview({ goal: "g", source: "local_fallback", fallback_reason: "kill_switch_active", tasks: [], safety: { tasks_created: 0, actions_executed: 0 } });
    expect(v).toMatchObject({ modelUsed: false, fallbackReason: "kill_switch_active", tasksCreated: 0, actionsExecuted: 0 });
    expect(mapPlanPreview({ goal: "g", source: "local" }).modelUsed).toBe(true);
  });
});

describe("ACT: review, confirm, submit for approval", () => {
  const task = buildTaskRequest(7, { title: " Fix ", description: "", priority: "medium" })!;
  const review = actReducer(ACT_IDLE, { type: "review", request: task });
  const sending = actReducer(review, { type: "send" });
  it("builds only creation requests", () => {
    expect(task).toEqual({ kind: "task", path: "/api/v1/organizations/7/tasks", body: { title: "Fix", description: "", priority: "medium" }, idempotent: true });
    expect(buildEngineeringRequest(7, { repositoryId: "3", title: "Audit", text: "Review the login flow" })).toMatchObject({
      path: "/api/v1/organizations/7/engineering/requests", body: { repository_id: 3, title: "Audit", request: "Review the login flow" }, idempotent: true });
    expect(buildBatchRequest(7, "grow sales")).toEqual({ kind: "batch", path: "/api/companies/7/planning/generate", body: { goal: "grow sales" }, idempotent: false });
    expect(buildTaskRequest(7, { title: "x", description: "", priority: "medium" })).toBeNull();
    expect(buildEngineeringRequest(7, { repositoryId: "", title: "Audit", text: "Review the login flow" })).toBeNull();
    expect(buildBatchRequest(7, "abc")).toBeNull();
    expect(ACT_KINDS).toHaveLength(3);
  });
  it("sends only a reviewed request, once", () => {
    expect(actReducer(ACT_IDLE, { type: "send" })).toBe(ACT_IDLE);
    expect(actReducer(ACT_IDLE, { type: "review", request: null })).toBe(ACT_IDLE);
    expect(sending.step).toBe("sending");
    expect(actReducer(sending, { type: "send" })).toBe(sending);
    expect(actReducer(sending, { type: "edit" })).toBe(sending);
    expect(actReducer(review, { type: "edit" })).toEqual(ACT_IDLE);
  });
  it("does not offer a blocked request again, and retries only idempotent transient failures", () => {
    for (const kind of ["denied", "stopped", "unavailable", "forbidden", "invalid", "conflict", "budget"] as const)
      expect(actReducer(sending, { type: "failed", kind })).toEqual(ACT_IDLE);
    expect(actReducer(sending, { type: "failed", kind: "network" }).step).toBe("review");
    const batch = actReducer(actReducer(ACT_IDLE, { type: "review", request: buildBatchRequest(7, "grow sales") }), { type: "send" }) as ActState;
    expect(actReducer(batch, { type: "failed", kind: "network" })).toEqual({ step: "edit", checkBeforeRetry: true });
  });
  it("links to the existing approval pages", () => {
    expect(mapActOutcome("task", { id: 4, status: "pending" })).toMatchObject({ taskId: 4, status: "pending", href: "/enterprise/approvals" });
    expect(mapActOutcome("engineering", { task_id: 9 }).href).toBe("/enterprise/engineering/9");
    expect(mapActOutcome("batch", { tasks: [1, 2, 3], source: "local_fallback", fallback_reason: "r" })).toMatchObject({ count: 3, fallbackReason: "r", href: "/enterprise/approvals" });
  });
});

describe("history", () => {
  it("is newest first, capped and truncated", () => {
    let h: HistoryEntry[] = [];
    for (let i = 0; i < HISTORY_CAP + 5; i++) h = addHistory(h, "ask", `q${i} ${"x".repeat(100)}`, "answered");
    expect(h).toHaveLength(HISTORY_CAP);
    expect(h[0].id).toBe(HISTORY_CAP + 5);
    expect(h[0].label).toHaveLength(80);
  });
});

describe("guarantees in the source", () => {
  const dir = resolve(__dirname, "../../_assistant");
  const source = readdirSync(dir).filter((f) => /\.tsx?$/.test(f)).map((f) => readFileSync(resolve(dir, f), "utf8")).join("\n");
  it("persists nothing", () => { expect(source).not.toMatch(/localStorage|sessionStorage|indexedDB|document\.cookie/); });
  it("posts only to the creation and read-only routes", () => {
    // every path literal of the assistant; approval, decision and execution routes are absent
    const paths = [...source.matchAll(/(?:org|company)Path\([^,()]+(?: as number)?, "([^"]+)"\)/g)].map((m) => m[1]).sort();
    expect(paths).toEqual(["/ai-ceo/plans/preview", "/engineering/repositories", "/engineering/requests", "/knowledge/public-query/confirm",
      "/knowledge/public-query/prepare", "/planning/generate", "/tasks"]);
  });
  it("has identical ar and en keys and every literal key it uses", () => {
    expect(Object.keys(AST_AR).sort()).toEqual(Object.keys(AST_EN).sort());
    expect(Object.keys(AST_AR).every((k) => k.startsWith("AST_"))).toBe(true);
    for (const [, k] of source.matchAll(/\bt\("([A-Za-z0-9_]+)"/g)) for (const l of ["ar", "en"] as const) expect(DICTS[l][k], `${l}:${k}`).toBeTruthy();
  });
  it("has a label for every dynamic key", () => {
    const keys = [
      ...["ask", "plan", "act"].map((m) => `AST_mode_${m}`),
      ...ACT_KINDS.flatMap((k) => ["kind", "kindHint", "confirmNote", "confirm", "done", "doneBody"].map((p) => `AST_${p}_${k}`)),
      ...["title", "description", "priority", "repository_id", "request", "goal"].map((f) => `AST_field_${f}`),
      ...["answered", "proposal", "submitted", "refused", "failed"].map((o) => `AST_outcome_${o}`),
      ...["denied", "stopped", "unavailable", "budget", "rate", "forbidden", "invalid", "conflict", "notfound", "network", "error"].map((k) => `AST_problem_${k}`),
      ...["low", "medium", "high", "urgent"].map((p) => `pr_${p}`),
    ];
    for (const k of keys) for (const l of ["ar", "en"] as const) expect(DICTS[l][k], `${l}:${k}`).toBeTruthy();
  });
});
