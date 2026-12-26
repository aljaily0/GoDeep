"use client";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useReducer, useState } from "react";
import "../../_design-system/styles/aurora.css";
import "../../_design-system/layouts/shell.css";
import "../enterprise.css";
import { AppShell } from "../../_design-system/layouts/AppShell";
import { Sidebar } from "../../_design-system/layouts/Sidebar";
import type { SidebarGroup } from "../../_design-system/layouts/Sidebar";
import { CommandPalette } from "../../_design-system/components/CommandPalette";
import { isPaletteShortcut } from "../../_design-system/components/palette-logic";
import type { Command } from "../../_design-system/components/palette-logic";
import { Button } from "../../_design-system/components/Button";
import { Icon } from "../../_design-system/components/Icon";
import { ToastProvider } from "../../_design-system/components/Toast";
import { MOBILE_QUERY, SIDEBAR_STORAGE_KEY, TABLET_QUERY, drawerReducer, initialCollapsed, isRail } from "../../_design-system/layouts/shell-logic";
import { useMediaQuery } from "../../_design-system/layouts/use-media-query";
import { useTheme } from "../../_design-system/theme/use-theme";
import { AssistantPanel } from "../_assistant/AssistantPanel";
import { isSelectableMembership } from "../_lib/auth-logic";
import { dirOf } from "../_lib/i18n";
import { NAV_GROUPS, buildCrumbs, filterNav, isActive } from "../_lib/nav";
import { SessionProvider, useSession } from "../_lib/session";
import { Loading, ProblemAlert } from "../_lib/ui";
import { CommandBar } from "./CommandBar";

function Shell({ children, anonFallback }: { children: React.ReactNode; anonFallback?: React.ReactNode }) {
  const s = useSession();
  const { t, lang } = s;
  const path = usePathname() || "";
  const router = useRouter();
  const dir = dirOf(lang);
  const ready = s.phase === "ready" && s.orgs.length > 0;

  const [collapsed, setCollapsed] = useState(false);
  const [mobileOpen, drawer] = useReducer(drawerReducer, false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [assistantOpen, setAssistantOpen] = useState(false);
  const mobile = useMediaQuery(MOBILE_QUERY);
  const rail = isRail(collapsed, mobile);
  const { toggle: toggleTheme } = useTheme();

  useEffect(() => {
    let saved: string | null = null;
    try { saved = localStorage.getItem(SIDEBAR_STORAGE_KEY); } catch { /* ignore */ }
    setCollapsed(initialCollapsed(saved, window.matchMedia(TABLET_QUERY).matches));
  }, []);
  const toggleSidebar = useCallback(() => setCollapsed((c) => { try { localStorage.setItem(SIDEBAR_STORAGE_KEY, c ? "0" : "1"); } catch { /* ignore */ } return !c; }), []);
  const closeDrawer = useCallback(() => drawer({ type: "close" }), []);

  // Keep the document language/direction in sync (root layout defaults to ar/rtl); restore on leave.
  useEffect(() => {
    const el = document.documentElement; const prev = [el.lang, el.dir];
    el.lang = lang; el.dir = dir;
    return () => { el.lang = prev[0]; el.dir = prev[1]; };
  }, [lang, dir]);

  // The off-canvas sidebar closes on navigation and when the viewport grows to desktop (Escape and scrim: AppShell).
  useEffect(() => { drawer({ type: "navigate" }); setAssistantOpen(false); }, [path]);
  useEffect(() => { drawer({ type: "viewport", mobile }); }, [mobile]);

  // Ctrl/Cmd+K opens the palette.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (isPaletteShortcut(e)) { e.preventDefault(); drawer({ type: "shortcut" }); setPaletteOpen((o) => !o); } };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // Navigation is permission-aware via the existing can(); before the session is ready only permission-free items show.
  const groups = useMemo(() => filterNav(NAV_GROUPS, (p) => ready && s.can(p)), [ready, s.permStatus, s.orgId]); // eslint-disable-line react-hooks/exhaustive-deps
  const sidebarGroups: SidebarGroup[] = groups.map((g) => ({
    id: g.id, label: t(g.labelKey), icon: g.icon,
    items: g.items.map((i) => ({
      id: i.id, label: t(i.labelKey), href: i.href, icon: i.icon, active: isActive(i, path),
      badge: i.status === "unavailable" ? t("unavailableBadge") : i.legacy ? t("legacyBadge") : undefined,
      unavailable: i.status === "unavailable",
    })),
  }));

  const commands: Command[] = useMemo(() => {
    const nav: Command[] = groups.flatMap((g) => g.items.map((i): Command => ({
      id: `nav-${i.id}`, label: t(i.labelKey), group: t("cmdGroupNav"), icon: i.icon, keywords: `${i.href} ${t(g.labelKey)}`,
      badge: i.status === "unavailable" ? t("unavailableBadge") : undefined, run: () => router.push(i.href),
    })));
    const orgs: Command[] = ready ? s.orgs.filter((o) => o.id !== s.orgId && isSelectableMembership(o)).map((o) => ({
      id: `org-${o.id}`, label: t("cmdSwitchOrg", { name: o.name }), group: t("cmdGroupOrg"), icon: "network", run: () => s.setOrg(o.id),
    })) : [];
    const actions: Command[] = [
      ...(ready ? [{ id: "assistant", label: t("AST_open"), group: t("cmdGroupActions"), icon: "model" as const, keywords: "assistant ai ask plan act مساعد اسأل خطط نفذ", run: () => setAssistantOpen(true) }] : []),
      { id: "lang", label: t("cmdLang"), group: t("cmdGroupActions"), icon: "globe", keywords: "language arabic english عربي لغة", run: () => s.setLang(lang === "ar" ? "en" : "ar") },
      { id: "theme", label: t("cmdTheme"), group: t("cmdGroupActions"), icon: "sun", keywords: "theme dark light مظهر داكن فاتح", run: toggleTheme },
      ...(ready ? [{ id: "logout", label: t("cmdLogout"), group: t("cmdGroupActions"), icon: "logout" as const, keywords: "logout sign out خروج", run: () => void s.logout() }] : []),
    ];
    return [...nav, ...orgs, ...actions];
  }, [groups, ready, s.orgs, s.orgId, lang, path]); // eslint-disable-line react-hooks/exhaustive-deps

  // "/" supplies its own full-screen sign-in instead of the "log in from the main app" panel; no chrome while the session is checked.
  if (anonFallback) {
    if (s.phase === "anon") return <>{anonFallback}</>;
    if (s.phase === "loading") return <div className="aurora au-boot" dir={dir} lang={lang}><Loading /></div>;
  }

  let content: React.ReactNode = children;
  if (s.phase === "loading") content = <Loading />;
  else if (s.phase === "anon") content = (
    <section className="au-panel" aria-labelledby="need-login"><h1 id="need-login">{t("needLoginTitle")}</h1>
      <p>{t("needLoginBody")}</p><Link href="/">{t("goLogin")}</Link></section>);
  else if (s.phase === "error") content = <ProblemAlert error={s.error} />;
  else if (s.orgs.length === 0) content = <div className="ent-alert ent-alert-info" role="status">{t("noOrgs")}</div>;

  const crumbs = buildCrumbs(NAV_GROUPS, path).map((c) => ({ label: t(c.labelKey), href: c.href }));

  return (
    <AppShell dir={dir} lang={lang} collapsed={rail} mobileOpen={mobileOpen} skipLabel={t("skip")} drawerLabel={t("navLabel")} langReady={s.langReady} mainId="ent-main"
      onCloseDrawer={closeDrawer}
      header={<CommandBar ready={ready} crumbs={crumbs} collapsed={rail} mobileOpen={mobileOpen} onOpenPalette={() => setPaletteOpen(true)} onOpenAssistant={() => setAssistantOpen(true)} onToggleSidebar={toggleSidebar} onOpenMobile={() => drawer({ type: "open" })} />}
      sidebar={<Sidebar groups={sidebarGroups} collapsed={rail} label={t("navLabel")} onNavigate={closeDrawer} onClose={closeDrawer} closeLabel={t("closeMenu")} />}>
      {ready && s.permStatus === "error" && <div className="au-banner au-banner--warning" role="alert"><Icon name="alert" /><div><strong>{t("permErrorTitle")}</strong><small>{t("permErrorBody")}</small></div><Button size="sm" onClick={s.reloadPermissions}>{t("retry")}</Button></div>}
      {content}
      {ready && <AssistantPanel open={assistantOpen} onClose={() => setAssistantOpen(false)} />}
      <CommandPalette open={paletteOpen} onClose={() => setPaletteOpen(false)} commands={commands}
        labels={{ title: t("paletteTitle"), placeholder: t("searchPlaceholder"), empty: t("paletteEmpty"), hintNavigate: t("hintNavigate"), hintSelect: t("hintSelect"), hintClose: t("hintClose") }} />
    </AppShell>
  );
}

function Toasts({ children }: { children: React.ReactNode }) {
  const { t } = useSession();
  return <ToastProvider dismissLabel={t("close")} regionLabel={t("notifications")}>{children}</ToastProvider>;
}

/** The AURORA shell (session, sidebar, header, palette, toasts). Used by /enterprise/* and by the business pages (/customers, /projects, ...). */
export function EnterpriseFrame({ children, anonFallback }: { children: React.ReactNode; anonFallback?: React.ReactNode }) {
  return <SessionProvider apiBase={process.env.NEXT_PUBLIC_ENTERPRISE_API_BASE || undefined}><Toasts><Shell anonFallback={anonFallback}>{children}</Shell></Toasts></SessionProvider>;
}
