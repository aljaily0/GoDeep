import { describe, expect, it } from "vitest";
import {
  CUSTOMER_STAGES, PRODUCT_STAGES, PROJECT_STATUSES, SOFTWARE_STATUSES, canBiz, countInOrder, filterByType, filterEntriesByType, formatMinor, groupInOrder, isCurrencyCode,
  isProjectOverdue, isValidApprovalNote, knownCurrencies, newRunRequestId, priceText, runsByTask, softwareProgress, sortProjects, sortSoftwareTasks, stageShares,
  summariseCurrencies, toMinorUnits, unfinishedDependencies,
} from "../business-logic";
import type { Project, SoftwareRun, SoftwareTask } from "../business-logic";
import { companyPath, createApiClient } from "../api-client";
import { DICTS } from "../i18n";
import { PERMS_BY_ROLE, canFor } from "./centers-access.fixture";

describe("permission gating (server permissions per role)", () => {
  it("customers: operator may create/edit but not delete", () => {
    expect(canBiz(canFor("operator"), "customers", "create")).toBe(true);
    expect(canBiz(canFor("operator"), "customers", "edit")).toBe(true);
    expect(canBiz(canFor("operator"), "customers", "delete")).toBe(false);
    expect(canBiz(canFor("manager"), "customers", "delete")).toBe(true);
    expect(canBiz(canFor("viewer"), "customers", "create")).toBe(false);
    expect(canBiz(canFor("viewer"), "customers", "read")).toBe(true);
  });
  it("projects/products: manager yes, operator read only", () => {
    for (const m of ["projects", "products"] as const) {
      expect(["create", "edit", "delete"].every((a) => canBiz(canFor("manager"), m, a as "create"))).toBe(true);
      expect(canBiz(canFor("operator"), m, "create")).toBe(false);
      expect(canBiz(canFor("operator"), m, "read")).toBe(true);
    }
  });
  it("finance: read owner/admin/manager, create owner/admin; no edit/delete exists", () => {
    expect(Object.keys(PERMS_BY_ROLE).filter((r) => canBiz(canFor(r), "finance", "read"))).toEqual(["owner", "admin", "manager"]);
    expect(Object.keys(PERMS_BY_ROLE).filter((r) => canBiz(canFor(r), "finance", "create"))).toEqual(["owner", "admin"]);
    expect(canBiz(() => true, "finance", "edit")).toBe(false);
    expect(canBiz(() => true, "finance", "delete")).toBe(false);
  });
  it("software: every member reads, owner/admin/manager manage; nothing without the permission", () => {
    expect(canBiz(canFor("manager"), "software", "create")).toBe(true);
    expect(canBiz(canFor("operator"), "software", "create")).toBe(false);
    expect(canBiz(canFor("operator"), "software", "read")).toBe(true);
    expect(canBiz(canFor("hacker"), "customers", "create")).toBe(false);
    expect(canBiz(() => false, "software", "read")).toBe(false);
  });
});

describe("grouping and counts", () => {
  const rows = [{ s: "lead" }, { s: "lead" }, { s: "customer" }, { s: "weird" }];
  it("keeps order, keeps empty groups, never drops unknown values", () => {
    const g = groupInOrder(rows, CUSTOMER_STAGES, (r) => r.s);
    expect(g.groups.map((x) => x.key)).toEqual([...CUSTOMER_STAGES]);
    expect(g.groups[0].items).toHaveLength(2);
    expect(g.groups[1].items).toHaveLength(0);
    expect(g.other).toEqual([{ s: "weird" }]);
    expect(groupInOrder([], PRODUCT_STAGES, (r: { s: string }) => r.s).groups.every((x) => x.items.length === 0)).toBe(true);
  });
  it("counts and stage shares (empty = zeros, no NaN)", () => {
    expect(countInOrder(rows, (r) => r.s)).toEqual({ lead: 2, customer: 1, weird: 1 });
    expect(stageShares({}, CUSTOMER_STAGES).every((s) => s.count === 0 && s.pct === 0)).toBe(true);
    const sh = stageShares({ lead: 1, customer: 3 }, CUSTOMER_STAGES);
    expect(sh.find((s) => s.key === "customer")?.pct).toBe(75);
    expect(sh.find((s) => s.key === "lead")?.pct).toBe(25);
  });
});

describe("projects", () => {
  const now = new Date("2026-06-15T00:00:00Z");
  const p = (id: number, status: string, due: string | null): Project => ({ id, name: "n" + id, description: "", status, owner_user_id: null, start_at: null, due_at: due });
  it("overdue only for open projects with a past due date", () => {
    expect(isProjectOverdue(p(1, "active", "2026-06-01T00:00:00Z"), now)).toBe(true);
    expect(isProjectOverdue(p(2, "completed", "2026-06-01T00:00:00Z"), now)).toBe(false);
    expect(isProjectOverdue(p(3, "cancelled", "2026-06-01T00:00:00Z"), now)).toBe(false);
    expect(isProjectOverdue(p(4, "planned", "2026-07-01T00:00:00Z"), now)).toBe(false);
    expect(isProjectOverdue(p(5, "on_hold", null), now)).toBe(false);
    expect(isProjectOverdue(p(6, "active", "garbage"), now)).toBe(false);
  });
  it("sorts overdue first, then due date, undated last", () => {
    const ids = sortProjects([p(1, "active", null), p(2, "active", "2026-08-01T00:00:00Z"), p(3, "active", "2026-06-01T00:00:00Z"), p(4, "active", "2026-07-01T00:00:00Z")], now).map((x) => x.id);
    expect(ids).toEqual([3, 4, 2, 1]);
  });
  it("status vocabulary starts with active", () => { expect(PROJECT_STATUSES[0]).toBe("active"); });
});

describe("products", () => {
  it("type filter and price text", () => {
    const rows = [{ product_type: "saas" }, { product_type: "digital" }];
    expect(filterByType(rows, "")).toHaveLength(2);
    expect(filterByType(rows, "saas")).toEqual([{ product_type: "saas" }]);
    expect(priceText("0")).toBeNull(); expect(priceText("0.00")).toBeNull(); expect(priceText("")).toBeNull(); expect(priceText(undefined)).toBeNull();
    expect(priceText(" 19.99 ")).toBe("19.99"); expect(priceText("free")).toBe("free");
    expect(PRODUCT_STAGES[0]).toBe("idea"); expect(PRODUCT_STAGES[5]).toBe("retired");
  });
});

describe("finance: currencies are never merged", () => {
  const totals = { USD: { income_minor: 100000, expense_minor: 25000, net_minor: 75000 }, EUR: { income_minor: 0, expense_minor: 500, net_minor: -500 }, SAR: { income_minor: 200, expense_minor: 100, net_minor: 100 } };
  it("one summary per currency, sorted, with expense share", () => {
    const s = summariseCurrencies(totals);
    expect(s.map((x) => x.currency)).toEqual(["EUR", "SAR", "USD"]);
    expect(s.find((x) => x.currency === "USD")).toMatchObject({ net_minor: 75000, expensePct: 25 });
    expect(s.find((x) => x.currency === "EUR")?.expensePct).toBeNull();
    // no combined row exists
    expect(s.some((x) => !/^[A-Z]{3}$/.test(x.currency))).toBe(false);
    expect(s.reduce((n, x) => n + x.net_minor, 0)).not.toBe(undefined);
  });
  it("handles missing/invalid server data without inventing numbers", () => {
    expect(summariseCurrencies(null)).toEqual([]);
    expect(summariseCurrencies({})).toEqual([]);
    expect(summariseCurrencies({ USD: { income_minor: NaN, expense_minor: 1, net_minor: 1 } as never })).toEqual([]);
  });
  it("formatMinor divides by 100 with two decimals and keeps the sign", () => {
    expect(formatMinor(123456)).toBe("1,234.56");
    expect(formatMinor(5)).toBe("0.05");
    expect(formatMinor(-1250)).toBe("-12.50");
    expect(formatMinor(0)).toBe("0.00");
  });
  it("toMinorUnits matches the classic Math.round(Number(x)*100) and rejects what the API rejects", () => {
    expect(toMinorUnits("12.50")).toBe(1250);
    expect(toMinorUnits("0.01")).toBe(1);
    expect(toMinorUnits("1.005")).toBe(Math.round(1.005 * 100));
    expect(toMinorUnits("0")).toBeNull(); expect(toMinorUnits("-3")).toBeNull(); expect(toMinorUnits("")).toBeNull(); expect(toMinorUnits("abc")).toBeNull();
    expect(toMinorUnits("0.004")).toBeNull(); expect(toMinorUnits("99999999999999")).toBeNull();
  });
  it("currency code and entry filters", () => {
    expect(isCurrencyCode("USD")).toBe(true); expect(isCurrencyCode("us")).toBe(false); expect(isCurrencyCode("US1")).toBe(false); expect(isCurrencyCode(" eur ")).toBe(true);
    const rows = [{ entry_type: "income" }, { entry_type: "expense" }];
    expect(filterEntriesByType(rows, "expense")).toEqual([{ entry_type: "expense" }]);
    expect(filterEntriesByType(rows, "")).toHaveLength(2);
    expect(knownCurrencies(["USD"], { EUR: 1 }, [{ currency: "SAR" }])).toEqual(["EUR", "SAR", "USD"]);
  });
});

describe("software factory", () => {
  const t = (id: number, status: string, deps: number[] = [], priority = "medium"): SoftwareTask => ({ id, project_id: 1, title: "t" + id, description: "", role: "backend", status, priority, dependencies: deps, created_at: "", updated_at: "" });
  it("dependencies: unfinished and missing ones are reported, done ones are not", () => {
    const all = [t(1, "done"), t(2, "backlog"), t(3, "blocked")];
    expect(unfinishedDependencies(t(9, "backlog", [1, 2, 3, 77]), all)).toEqual([2, 3, 77]);
    expect(unfinishedDependencies({ dependencies: [] }, all)).toEqual([]);
  });
  it("progress counts done tasks; empty is 0%", () => {
    expect(softwareProgress([])).toEqual({ done: 0, total: 0, pct: 0 });
    expect(softwareProgress([t(1, "done"), t(2, "backlog"), t(3, "done"), t(4, "blocked")])).toEqual({ done: 2, total: 4, pct: 50 });
  });
  it("sorts by priority then id", () => {
    expect(sortSoftwareTasks([t(1, "backlog", [], "low"), t(2, "backlog", [], "critical"), t(3, "backlog", [], "critical")]).map((x) => x.id)).toEqual([2, 3, 1]);
    expect(SOFTWARE_STATUSES).toEqual(["backlog", "in_progress", "blocked", "done"]);
  });
  it("runs grouped per task, newest first", () => {
    const r = (id: number, task_id: number): SoftwareRun => ({ id, task_id, status: "awaiting_approval", execution_mode: "", request_id: "", approval_note: "", created_at: "" });
    const m = runsByTask([r(1, 5), r(2, 5), r(3, 6)]);
    expect(m.get(5)?.map((x) => x.id)).toEqual([2, 1]); expect(m.get(6)).toHaveLength(1); expect(m.get(7)).toBeUndefined();
  });
  it("approval note rule and run request id format", () => {
    expect(isValidApprovalNote("    ok  ")).toBe(false); expect(isValidApprovalNote("good reason")).toBe(true);
    expect(newRunRequestId(1700000000000, 0.123456789)).toMatch(/^[A-Za-z0-9._:-]{8,100}$/);
    expect(newRunRequestId(1, 0)).toMatch(/^[A-Za-z0-9._:-]{8,100}$/);
    expect(newRunRequestId()).not.toBe(newRunRequestId(0, 0.5));
  });
});

describe("api client: classic endpoints", () => {
  it("companyPath builds /api/companies/{id}/...", () => { expect(companyPath(7, "/customers")).toBe("/api/companies/7/customers"); });
  it("patch and delete send the right method, auth and body; legacy {detail} errors keep the server message", async () => {
    const calls: { url: string; init: RequestInit }[] = [];
    const f = async (url: string, init: RequestInit) => { calls.push({ url, init }); return url.includes("fail") ? new Response(JSON.stringify({ detail: "غير مسموح" }), { status: 403 }) : new Response(JSON.stringify({ ok: true }), { status: 200 }); };
    const c = createApiClient({ baseUrl: "/p", getToken: () => "tok", fetchImpl: f as unknown as typeof fetch });
    await c.patch("/api/companies/1/customers/2", { body: { stage: "lost" } });
    await c.del("/api/companies/1/customers/2");
    expect(calls[0].init.method).toBe("PATCH"); expect(calls[0].init.body).toBe(JSON.stringify({ stage: "lost" }));
    expect((calls[0].init.headers as Record<string, string>).Authorization).toBe("Bearer tok");
    expect(calls[1].init.method).toBe("DELETE"); expect(calls[1].init.body).toBeUndefined();
    const err = (await c.del("/api/companies/1/fail").catch((e) => e)) as { status: number; detail: string };
    expect(err.status).toBe(403); expect(err.detail).toBe("غير مسموح");
  });
});

describe("dictionary", () => {
  it("every bz_ key exists in both languages and strings that embed ids carry bidi isolates in Arabic", () => {
    const ar = Object.keys(DICTS.ar).filter((k) => k.startsWith("bz_")).sort(), en = Object.keys(DICTS.en).filter((k) => k.startsWith("bz_")).sort();
    expect(ar).toEqual(en);
    expect(ar.length).toBeGreaterThan(150);
    for (const k of ["bz_sf_runRequested", "bz_sf_runN", "bz_sf_approveTitle"]) expect(DICTS.ar[k]).toContain("\u2066#{id}\u2069");
    // every stage/status/priority/role used by the pages has a label
    const need = [...CUSTOMER_STAGES.map((s) => `bz_cu_stage_${s}`), ...PROJECT_STATUSES.map((s) => `bz_pj_status_${s}`), ...PRODUCT_STAGES.map((s) => `bz_pd_stage_${s}`),
      ...SOFTWARE_STATUSES.map((s) => `bz_sf_st_${s}`)];
    for (const k of need) { expect(DICTS.ar[k]).toBeTruthy(); expect(DICTS.en[k]).toBeTruthy(); }
  });
});
