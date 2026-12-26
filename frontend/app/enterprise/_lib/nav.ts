/**
 * Navigation model for the AURORA shell: groups -> items, permission filtering, active matching, breadcrumbs.
 * Pure (no React) so it is unit-tested. Permission strings are the ones consumed by `can()` in permissions.ts;
 * the frontend only hides links - the backend remains the authority.
 */
import type { IconName } from "../../_design-system/components/Icon";

export interface NavItem {
  id: string;
  labelKey: string;
  href: string;
  icon: IconName;
  /** null = visible to every member. */
  perm: string | null;
  /** live: backed by a real page/endpoint. unavailable: placeholder page, no backend. */
  status: "live" | "unavailable";
  /** Existing page outside the enterprise area (classic UI). */
  legacy?: boolean;
  /** exact match only (used for the overview route). */
  exact?: boolean;
}
export interface NavGroup { id: string; labelKey: string; icon: IconName; items: NavItem[] }

const U = (slug: string) => `/enterprise/unavailable/${slug}`;

export const NAV_GROUPS: NavGroup[] = [
  { id: "command", labelKey: "grp_command", icon: "dashboard", items: [
    { id: "overview", labelKey: "nav_overview", href: "/enterprise", icon: "dashboard", perm: null, status: "live", exact: true },
  ] },
  { id: "operations", labelKey: "grp_operations", icon: "tasks", items: [
    { id: "ops", labelKey: "nav_ops", href: "/", icon: "list", perm: "tasks.read", status: "live", exact: true },
    { id: "tasks", labelKey: "nav_tasks", href: "/enterprise/tasks", icon: "tasks", perm: "tasks.read", status: "live" },
    { id: "approvals", labelKey: "nav_approvals", href: "/enterprise/approvals", icon: "approvals", perm: "tasks.read", status: "live" },
  ] },
  { id: "engineering", labelKey: "grp_engineering", icon: "factory", items: [
    { id: "engineering-journey", labelKey: "ENG_nav", href: "/enterprise/engineering", icon: "cpu", perm: "tasks.read", status: "live" },
    { id: "software-factory", labelKey: "nav_software_factory", href: "/software-factory", icon: "factory", perm: "software.read", status: "live" },
    { id: "deployment", labelKey: "nav_deployment", href: U("deployment"), icon: "deploy", perm: null, status: "unavailable" },
    { id: "evolution", labelKey: "nav_evolution", href: U("evolution"), icon: "evolution", perm: null, status: "unavailable" },
  ] },
  { id: "intelligence", labelKey: "grp_intelligence", icon: "agents", items: [
    { id: "agents", labelKey: "nav_agents", href: "/enterprise/agents", icon: "agents", perm: "agents.read", status: "live" },
    { id: "verification", labelKey: "nav_verification", href: U("verification"), icon: "verify", perm: null, status: "unavailable" },
    { id: "models", labelKey: "nav_models", href: U("models"), icon: "model", perm: null, status: "unavailable" },
  ] },
  { id: "security", labelKey: "grp_security", icon: "shield", items: [
    { id: "members", labelKey: "nav_members", href: "/enterprise/members", icon: "users", perm: "members.read", status: "live" },
    { id: "audit", labelKey: "nav_audit", href: "/enterprise/audit", icon: "audit", perm: "audit.read", status: "live" },
    { id: "ai-governance", labelKey: "AIG_nav", href: "/enterprise/ai-governance", icon: "model", perm: "security.read", status: "live" },
    { id: "soc", labelKey: "nav_soc", href: U("soc"), icon: "shield", perm: null, status: "unavailable" },
    { id: "noc", labelKey: "nav_noc", href: U("noc"), icon: "network", perm: null, status: "unavailable" },
  ] },
  { id: "assets", labelKey: "grp_assets", icon: "box", items: [
    { id: "assets", labelKey: "nav_assets", href: U("assets"), icon: "box", perm: null, status: "unavailable" },
    { id: "continuity", labelKey: "nav_continuity", href: U("continuity"), icon: "backup", perm: null, status: "unavailable" },
  ] },
  { id: "business", labelKey: "grp_business", icon: "finance", items: [
    { id: "customers", labelKey: "nav_customers", href: "/customers", icon: "users", perm: "crm.read", status: "live" },
    { id: "products", labelKey: "nav_products", href: "/products", icon: "box", perm: "projects.read", status: "live" },
    { id: "projects", labelKey: "nav_projects", href: "/projects", icon: "project", perm: "projects.read", status: "live" },
    { id: "finance", labelKey: "nav_finance", href: "/finance", icon: "finance", perm: "finance.read", status: "live" },
  ] },
];

/** Hide items the role cannot use and drop groups left empty. Unavailable placeholders need no permission. */
export function filterNav(groups: NavGroup[], can: (perm: string) => boolean): NavGroup[] {
  return groups
    .map((g) => ({ ...g, items: g.items.filter((i) => i.perm === null || can(i.perm)) }))
    .filter((g) => g.items.length > 0);
}

export function isActive(item: Pick<NavItem, "href" | "exact">, path: string): boolean {
  const p = path.replace(/\/+$/, "") || "/";
  return item.exact ? p === item.href : p === item.href || p.startsWith(item.href + "/");
}

export function findItem(groups: NavGroup[], path: string): { group: NavGroup; item: NavItem } | null {
  let best: { group: NavGroup; item: NavItem } | null = null;
  for (const group of groups) for (const item of group.items) {
    if (isActive(item, path) && (!best || item.href.length > best.item.href.length)) best = { group, item };
  }
  return best;
}

export interface CrumbSpec { labelKey: string; href?: string }
/** Root (Enterprise Command) > group > page. The overview itself is a single crumb. */
export function buildCrumbs(groups: NavGroup[], path: string): CrumbSpec[] {
  const root: CrumbSpec = { labelKey: "brand", href: "/enterprise" };
  const hit = findItem(groups, path);
  if (!hit) return [{ ...root, href: undefined }];
  if (hit.item.id === "overview") return [{ labelKey: "nav_overview" }];
  return [{ labelKey: "nav_overview", href: "/enterprise" }, { labelKey: hit.group.labelKey }, { labelKey: hit.item.labelKey }];
}
