import { describe, expect, it } from "vitest";
import { DICTS, dirOf, formatDate, formatNumber, isLang, translate } from "../i18n";
import { NAV_GROUPS, buildCrumbs, filterNav, findItem, isActive } from "../nav";
import { PERMS_IDLE, hasPermission, permsReady } from "../permissions";
import { ROLE_FIXTURE } from "./role-fixture";

// "" = permissions not loaded (fail closed).
const ids = (r: string) => filterNav(NAV_GROUPS, (p) => hasPermission(r ? permsReady(1, new Set(ROLE_FIXTURE[r] ?? [])) : PERMS_IDLE, 1, p)).flatMap((g) => g.items.map((i) => i.id));

describe("i18n and direction", () => {
  it("maps language to direction and validates", () => {
    expect(dirOf("ar")).toBe("rtl"); expect(dirOf("en")).toBe("ltr");
    expect(isLang("ar")).toBe(true); expect(isLang("fr")).toBe(false);
  });
  it("both dictionaries have the same keys (no missing translations)", () => {
    const a = Object.keys(DICTS.ar).sort(), e = Object.keys(DICTS.en).sort();
    expect(a.filter((k) => !e.includes(k))).toEqual([]);
    expect(e.filter((k) => !a.includes(k))).toEqual([]);
  });
  it("interpolates repeated params and falls back to the key", () => {
    expect(translate("en", "cc_truncated", { n: 600 })).toBe("600+ (first 600 only)");
    expect(translate("en", "nope.key")).toBe("nope.key");
  });
  it("formats numbers/dates with Intl per locale", () => {
    expect(formatNumber("en", 1234567)).toBe("1,234,567");
    expect(formatNumber("ar", 1234)).toBe(new Intl.NumberFormat("ar").format(1234)); // digit shapes are ICU/browser dependent
    expect(formatDate("en", null)).toBe("\u2014");
    expect(formatDate("en", "2026-03-05T10:20:00Z")).toMatch(/2026/);
    expect(formatDate("en", "garbage")).toBe("garbage");
  });
});

describe("permission-aware navigation", () => {
  it("viewer sees no audit/finance/approval-less items but can read tasks, agents, crm, projects", () => {
    const v = ids("viewer");
    expect(v).toContain("tasks"); expect(v).toContain("agents"); expect(v).toContain("customers");
    expect(v).not.toContain("audit"); expect(v).not.toContain("finance");
  });
  it("operator has no finance/audit; manager gets audit and finance", () => {
    expect(ids("operator")).not.toContain("audit"); expect(ids("operator")).not.toContain("finance");
    expect(ids("manager")).toContain("audit"); expect(ids("manager")).toContain("finance");
  });
  it("owner sees every live item; unavailable placeholders are visible to everyone and marked unavailable", () => {
    const owner = ids("owner");
    for (const g of NAV_GROUPS) for (const i of g.items) expect(owner).toContain(i.id);
    expect(ids("")).toEqual(NAV_GROUPS.flatMap((g) => g.items).filter((i) => i.perm === null).map((i) => i.id));
    for (const g of NAV_GROUPS) for (const i of g.items) if (i.status === "unavailable") expect(i.href).toMatch(/^\/enterprise\/unavailable\//);
  });
  it("drops groups that become empty", () => {
    const groups = filterNav(NAV_GROUPS, () => false);
    expect(groups.find((g) => g.id === "business")).toBeUndefined();
    expect(groups.find((g) => g.id === "command")).toBeDefined();
  });
  it("keeps existing routes unchanged", () => {
    const hrefs = NAV_GROUPS.flatMap((g) => g.items).filter((i) => i.status === "live").map((i) => i.href);
    expect(hrefs).toEqual(expect.arrayContaining(["/enterprise", "/enterprise/tasks", "/enterprise/approvals", "/enterprise/audit", "/enterprise/agents", "/customers", "/finance", "/products", "/projects", "/software-factory"]));
  });
  it("software factory is gated by the backend permission software.read (not projects.read)", () => {
    const item = NAV_GROUPS.flatMap((g) => g.items).find((i) => i.id === "software-factory")!;
    expect(item.perm).toBe("software.read");
    expect(filterNav(NAV_GROUPS, (p) => p === "projects.read").flatMap((g) => g.items).map((i) => i.id)).not.toContain("software-factory");
  });
});

describe("active matching and breadcrumbs", () => {
  it("overview is exact; others match by prefix", () => {
    const o = findItem(NAV_GROUPS, "/enterprise")!.item;
    expect(o.id).toBe("overview");
    expect(isActive(o, "/enterprise/tasks")).toBe(false);
    expect(findItem(NAV_GROUPS, "/enterprise/tasks/")!.item.id).toBe("tasks");
    expect(findItem(NAV_GROUPS, "/enterprise/unavailable/soc")!.item.id).toBe("soc");
    expect(findItem(NAV_GROUPS, "/nothing")).toBeNull();
  });
  it("builds crumbs overview > group > page", () => {
    expect(buildCrumbs(NAV_GROUPS, "/enterprise")).toEqual([{ labelKey: "nav_overview" }]);
    expect(buildCrumbs(NAV_GROUPS, "/enterprise/audit").map((c) => c.labelKey)).toEqual(["nav_overview", "grp_security", "nav_audit"]);
  });
});
