import { describe, expect, it } from "vitest";
import {
  UNAVAILABLE_CENTERS, agentState, awaitingApproval, customerFigures, fleetFigures, ledgerMonths, ledgerTotals, missingContact, monogram, newest,
  portfolioFigures, productFigures, scheduleElapsed, segments, unavailableInfo,
} from "../../_centers/figures";
import { BIZ_PERMS } from "../business-logic";
import { DICTS } from "../i18n";
import { NAV_GROUPS } from "../nav";
import { PERMS_BY_ROLE } from "./centers-access.fixture";

const c = (id: number, stage: string, email = "", phone = "") => ({ id, stage, email, phone });
const e = (id: number, entry_type: string, amount_minor: number, currency = "USD", entry_date: string | null = new Date(2026, 0, 15).toISOString()) => ({ id, entry_type, amount_minor, currency, entry_date });

describe("customers", () => {
  it("figures for quantity 0, 1, 2, more and mixed stages", () => {
    expect(customerFigures([])).toEqual({ total: 0, open: 0, won: 0, lost: 0, winRate: null });
    expect(customerFigures([c(1, "lead")])).toMatchObject({ total: 1, open: 1, winRate: null });
    expect(customerFigures([c(1, "customer"), c(2, "lost")])).toMatchObject({ total: 2, won: 1, winRate: 50 });
    expect(customerFigures([c(1, "lead"), c(2, "qualified"), c(3, "proposal"), c(4, "customer"), c(5, "customer"), c(6, "lost"), c(7, "odd")]))
      .toEqual({ total: 7, open: 3, won: 2, lost: 1, winRate: 67 });
  });
  it("newest first without mutating; missing contact ignores lost and keeps phone-only as reachable", () => {
    const rows = [c(1, "lead"), c(3, "lost"), c(2, "lead", "", "555")];
    expect(newest(rows, 2).map((x) => x.id)).toEqual([3, 2]);
    expect(rows.map((x) => x.id)).toEqual([1, 3, 2]);
    expect(missingContact(rows).map((x) => x.id)).toEqual([1]);
  });
});

describe("products and projects", () => {
  it("product figures and monogram", () => {
    expect(productFigures([{ status: "idea" }, { status: "beta" }, { status: "launched" }, { status: "retired" }, { status: "x" }])).toEqual({ total: 5, pipeline: 2, launched: 1, retired: 1 });
    expect(monogram("  aurora core engine ")).toBe("AC");
    expect(monogram("منصة")).toBe("م");
    expect(monogram("")).toBe("");
  });
  it("portfolio figures and status segments", () => {
    const rows = [{ status: "active" }, { status: "active" }, { status: "on_hold" }, { status: "completed" }, { status: "cancelled" }];
    expect(portfolioFigures(rows)).toEqual({ total: 5, active: 2, planned: 0, onHold: 1, closed: 2 });
    expect(segments(["active", "planned"], ["active", "active", "planned", "other"])).toEqual([{ key: "active", count: 2, pct: 67 }, { key: "planned", count: 1, pct: 33 }]);
    expect(segments(["active"], [])).toEqual([{ key: "active", count: 0, pct: 0 }]);
  });
  it("elapsed time is clamped and never guessed", () => {
    const now = new Date("2026-01-06T00:00:00Z");
    expect(scheduleElapsed("2026-01-01T00:00:00Z", "2026-01-11T00:00:00Z", now)).toBe(50);
    expect(scheduleElapsed("2026-02-01T00:00:00Z", "2026-03-01T00:00:00Z", now)).toBe(0);
    expect(scheduleElapsed("2025-01-01T00:00:00Z", "2025-02-01T00:00:00Z", now)).toBe(100);
    expect(scheduleElapsed(null, "2026-03-01T00:00:00Z", now)).toBeNull();
    expect(scheduleElapsed("2026-03-01T00:00:00Z", "2026-03-01T00:00:00Z", now)).toBeNull();
    expect(scheduleElapsed("bad", "2026-03-01T00:00:00Z", now)).toBeNull();
  });
});

describe("finance ledger", () => {
  it("sums integer minor units per currency and never merges", () => {
    expect(ledgerTotals([])).toEqual([]);
    expect(ledgerTotals([e(1, "income", 10)])).toEqual([{ currency: "USD", income_minor: 10, expense_minor: 0, net_minor: 10 }]);
    expect(ledgerTotals([e(1, "income", 10), e(2, "expense", 25)])[0].net_minor).toBe(-15);
    expect(ledgerTotals([e(1, "income", 10), e(2, "income", 20), e(3, "expense", 5), e(4, "expense", 7, "EUR"), e(5, "other", 99)])).toEqual([
      { currency: "EUR", income_minor: 0, expense_minor: 7, net_minor: -7 },
      { currency: "USD", income_minor: 30, expense_minor: 5, net_minor: 25 },
    ]);
  });
  it("groups by month, newest first, undated last, keeping order inside a month", () => {
    const months = ledgerMonths([e(1, "income", 1, "USD", null), e(2, "income", 2, "USD", new Date(2026, 0, 2).toISOString()), e(3, "expense", 3, "USD", new Date(2026, 1, 2).toISOString()), e(4, "income", 4, "USD", new Date(2026, 0, 1).toISOString())]);
    expect(months.map((m) => m.month)).toEqual(["2026-02", "2026-01", ""]);
    expect(months[1].entries.map((x) => x.id)).toEqual([2, 4]);
    expect(months[1].totals[0].income_minor).toBe(6);
  });
});

describe("software pipeline and agent fleet", () => {
  it("approval queue oldest first", () => {
    expect(awaitingApproval([{ id: 3, status: "awaiting_approval" }, { id: 1, status: "done" }, { id: 2, status: "awaiting_approval" }]).map((r) => r.id)).toEqual([2, 3]);
  });
  it("fleet figures and execution state", () => {
    const r = (running: number, awaitingApproval: number, lastStatus: string | null) => ({ runs: 3, running, failed: 1, blocked: 1, awaitingApproval, lastStatus });
    expect(fleetFigures([])).toEqual({ agents: 0, runs: 0, running: 0, attention: 0, awaiting: 0 });
    expect(fleetFigures([r(1, 2, "running"), r(0, 0, "failed")])).toEqual({ agents: 2, runs: 6, running: 1, attention: 4, awaiting: 2 });
    expect([agentState(r(1, 1, "failed")), agentState(r(0, 1, "blocked")), agentState(r(0, 1, "succeeded")), agentState(r(0, 0, "succeeded"))]).toEqual(["running", "attention", "awaiting", "idle"]);
  });
});

describe("unavailable centers", () => {
  const items = NAV_GROUPS.flatMap((g) => g.items);
  it("describes every unavailable navigation entry and nothing else, in both languages", () => {
    const slugs = items.filter((i) => i.status === "unavailable").map((i) => i.href.split("/").pop()).sort();
    expect(UNAVAILABLE_CENTERS.map((x) => x.slug).sort()).toEqual(slugs);
    for (const s of slugs) for (const part of ["what", "why", "today"]) for (const lang of ["ar", "en"] as const) expect(DICTS[lang][`CT_un_${s}_${part}`]).toBeTruthy();
    expect(unavailableInfo("nope")).toBeNull();
  });
  it("links only to live pages with the permission the navigation uses", () => {
    for (const rel of UNAVAILABLE_CENTERS.flatMap((x) => x.related)) {
      const nav = items.find((i) => i.href === rel.href);
      expect(nav).toMatchObject({ status: "live", perm: rel.perm, labelKey: rel.labelKey });
    }
  });
});

describe("permissions and dictionary", () => {
  it("every gating permission exists in the server policy", () => {
    const all = new Set(Object.values(PERMS_BY_ROLE).flat());
    for (const p of Object.values(BIZ_PERMS).flatMap((m) => Object.values(m))) expect(all.has(p)).toBe(true);
  });
  it("CT_ keys exist in both languages", () => {
    const keys = (l: "ar" | "en") => Object.keys(DICTS[l]).filter((k) => k.startsWith("CT_")).sort();
    expect(keys("ar")).toEqual(keys("en"));
    for (const s of ["running", "attention", "awaiting", "idle"]) expect(DICTS.en[`CT_ag_state_${s}`]).toBeTruthy();
  });
});
