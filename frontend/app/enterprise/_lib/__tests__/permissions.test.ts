import { describe, expect, it } from "vitest";
import { checkKillReason, killChangeBody } from "../agents-logic";
import { translate } from "../i18n";
import { recordStateText } from "../legacy-ops-logic";
import { PERMS_IDLE, hasPermission, parsePermissions, permsError, permsLoading, permsReady } from "../permissions";
import { ROLE_FIXTURE } from "./role-fixture";

const body = (companyId: number, permissions: unknown) => ({ company_id: companyId, role: "manager", policy_version: "1.3.0", permissions });

describe("backend-driven permissions (fail closed)", () => {
  it("parses a valid response for the requested company", () => {
    const set = parsePermissions(body(7, ROLE_FIXTURE.manager), 7);
    expect(set).not.toBeNull();
    expect(set!.has("tasks.approve")).toBe(true);
    expect(set!.has("agents.manage")).toBe(false);
  });
  it("rejects malformed or mismatched responses (null = error state)", () => {
    expect(parsePermissions(null, 7)).toBeNull();
    expect(parsePermissions("x", 7)).toBeNull();
    expect(parsePermissions({}, 7)).toBeNull();
    expect(parsePermissions(body(8, ["tasks.read"]), 7)).toBeNull();           // another company's answer
    expect(parsePermissions(body(7, "tasks.read"), 7)).toBeNull();
    expect(parsePermissions(body(7, ["tasks.read", 5]), 7)).toBeNull();
  });
  it("is false while idle, loading and on error, even for a previously known list", () => {
    expect(hasPermission(PERMS_IDLE, 7, "tasks.read")).toBe(false);
    expect(hasPermission(permsLoading(7), 7, "tasks.read")).toBe(false);
    expect(hasPermission(permsError(7), 7, "tasks.read")).toBe(false);
    expect(hasPermission(permsError(7), 7, "agents.manage")).toBe(false);
  });
  it("is true only for a loaded list of the current company", () => {
    const st = permsReady(7, new Set(ROLE_FIXTURE.admin));
    expect(hasPermission(st, 7, "agents.manage")).toBe(true);
    expect(hasPermission(st, 7, "company.manage")).toBe(false);
    expect(hasPermission(st, 8, "agents.manage")).toBe(false); // company switched, refetch pending: stale list is not trusted
    expect(hasPermission(st, null, "agents.manage")).toBe(false);
  });
  it("viewer/manager never get agents.manage; owner/admin do", () => {
    const has = (r: string) => hasPermission(permsReady(1, new Set(ROLE_FIXTURE[r])), 1, "agents.manage");
    expect([has("viewer"), has("operator"), has("manager"), has("admin"), has("owner")]).toEqual([false, false, false, true, true]);
  });
});

describe("kill switch change form", () => {
  it("validates the reason like the backend (3..500, trimmed)", () => {
    expect(checkKillReason("")).toBe("short");
    expect(checkKillReason("  ab  ")).toBe("short");
    expect(checkKillReason(" abc ")).toBe("ok");
    expect(checkKillReason("x".repeat(500))).toBe("ok");
    expect(checkKillReason("x".repeat(501))).toBe("long");
  });
  it("builds the exact PUT body", () => {
    expect(killChangeBody(true, "  incident 42  ")).toEqual({ active: true, reason: "incident 42" });
    expect(killChangeBody(false, "resolved")).toEqual({ active: false, reason: "resolved" });
  });
});

describe("records table enum translation", () => {
  const tAr = (k: string) => translate("ar", k), tEn = (k: string) => translate("en", k);
  it("translates customer stage, project status, product status/type, finance entry type", () => {
    expect(recordStateText("customers", { id: 1, name: "A", stage: "lost" }, tAr)).toBe("مفقود");
    expect(recordStateText("customers", { id: 1, stage: "lost" }, tEn)).toBe("Lost");
    expect(recordStateText("projects", { status: "on_hold" }, tEn)).toBe("On hold");
    expect(recordStateText("projects", { status: "completed" }, tAr)).toBe("مكتمل");
    expect(recordStateText("products", { status: "launched", product_type: "saas" }, tEn)).toBe("Launched · SaaS");
    expect(recordStateText("products", { status: "beta", product_type: "service" }, tAr)).toBe("تجريبي · خدمة");
    expect(recordStateText("finance", { entry_type: "expense" }, tEn)).toBe("Expense");
    expect(recordStateText("finance", { entry_type: "income" }, tAr)).toBe("إيراد");
    expect(recordStateText("agent-executions", { status: "succeeded" }, tEn)).toBe("Succeeded");
  });
  it("falls back to the raw value for unknown values and unmapped modules", () => {
    expect(recordStateText("customers", { stage: "weird_new" }, tEn)).toBe("weird_new");
    expect(recordStateText("products", { status: "idea", product_type: "hardware" }, tEn)).toBe("Idea · hardware");
    expect(recordStateText("audit", { action: "task.created" }, tEn)).toBe("task.created");
    expect(recordStateText("notifications", { message: "m" }, tEn)).toBe("m");
    expect(recordStateText("customers", { id: 1 }, tEn)).toBe('{"id":1}');
  });
});
