"use client";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import type { ButtonHTMLAttributes, ReactNode, Ref } from "react";
import { Icon } from "../../_design-system/components/Icon";
import { IconButton } from "../../_design-system/components/Button";
import { Avatar } from "../../_design-system/components/Avatar";
import { Badge, StatusIndicator } from "../../_design-system/components/Badge";
import { Breadcrumbs } from "../../_design-system/components/Breadcrumbs";
import type { Crumb } from "../../_design-system/components/Breadcrumbs";
import { LanguageToggle } from "../../_design-system/components/LanguageToggle";
import { ThemeToggle } from "../../_design-system/components/ThemeToggle";
import { PREFS_INLINE_QUERY } from "../../_design-system/layouts/shell-logic";
import { useMediaQuery } from "../../_design-system/layouts/use-media-query";
import { dirOf, formatDate, formatNumber } from "../_lib/i18n";
import { isSelectableMembership } from "../_lib/auth-logic";
import { useSession } from "../_lib/session";
import { useHealth, useNotifications } from "../_lib/use-shell-data";

type TriggerProps = ButtonHTMLAttributes<HTMLButtonElement> & { ref: Ref<HTMLButtonElement> };

/** Popover that closes on Escape (returning focus to its trigger), on outside click and when focus leaves it. */
function Popover({ label, trigger, children }: { label: string; trigger: (props: TriggerProps) => ReactNode; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const btn = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!open) return;
    const onDoc = (e: MouseEvent) => { if (!root.current?.contains(e.target as Node)) setOpen(false); };
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") { setOpen(false); btn.current?.focus(); } };
    document.addEventListener("mousedown", onDoc); document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("mousedown", onDoc); document.removeEventListener("keydown", onKey); };
  }, [open]);
  return (
    <div className="au-menu" ref={root}
      onBlur={(e) => { if (e.relatedTarget && !e.currentTarget.contains(e.relatedTarget as Node)) setOpen(false); }}>
      {trigger({ ref: btn, "aria-haspopup": "true", "aria-expanded": open, onClick: () => setOpen((o) => !o) })}
      {open && <div className="au-menu-pop" role="group" aria-label={label}>{children}</div>}
    </div>
  );
}

function Notifications() {
  const { t, lang } = useSession();
  const n = useNotifications(true);
  return (
    <Popover label={t("notifications")} trigger={(p) => (
      <IconButton {...p} label={t("notifications")} outline><Icon name="bell" />
        {n.unread > 0 && <span className="au-count" aria-label={t("notificationsUnread", { n: n.unread })}>{formatNumber(lang, n.unread)}</span>}
      </IconButton>
    )}>
      <h3>{t("notifications")}</h3>
      {n.error ? <div className="au-menu-text" role="alert">{t("notificationsError")}</div>
        : n.data && n.data.items.length === 0 ? <div className="au-menu-text">{t("notificationsEmpty")}</div>
        : <ul className="au-notif-list">{(n.data?.items ?? []).map((x) => (
            <li key={x.id}><strong>{x.title}</strong><small>{x.body}</small><small>{formatDate(lang, x.created_at)}</small></li>))}</ul>}
    </Popover>
  );
}

function Health() {
  const { t } = useSession();
  const h = useHealth();
  const map = { checking: ["neutral", t("healthChecking")], ok: ["success", t("healthOk")], degraded: ["warning", t("healthDegraded")], down: ["error", t("healthDown")] } as const;
  const [tone, text] = map[h.state];
  return (
    <span className="au-hide-sm" title={t("healthNote")}>
      <span className="au-sr-only">{t("health")}: </span>
      <StatusIndicator tone={tone} label={text} pulse={h.state === "checking"} />
    </span>
  );
}

function Preferences() {
  const { t, lang, setLang } = useSession();
  return (
    <>
      <ThemeToggle dir={dirOf(lang)} labels={{ group: t("themeGroup"), system: t("themeSystem"), light: t("themeLight"), dark: t("themeDark") }} />
      <LanguageToggle value={lang} onChange={setLang} label={t("langGroup")} />
    </>
  );
}

function OrgSelect() {
  const s = useSession();
  return (
    <select className="au-select" aria-label={s.t("orgSwitch")} title={s.t("orgSwitch")} value={s.orgId ?? ""} onChange={(e) => s.setOrg(Number(e.target.value))}>
      {s.orgs.map((o) => <option key={o.id} value={o.id} disabled={!isSelectableMembership(o)}>{o.name}</option>)}
    </select>
  );
}

/** User identity and sign-out; on narrower screens it also holds the preferences (and, on mobile, the organisation). */
function Account({ ready, prefsInline }: { ready: boolean; prefsInline: boolean }) {
  const s = useSession();
  const { t } = s;
  const name = s.me?.full_name || s.me?.email || "";
  if (!ready && prefsInline) return null;
  const label = ready ? t("userMenu") : t("preferences");
  return (
    <Popover label={label} trigger={(p) => ready ? (
      <button {...p} type="button" className="au-account" aria-label={`${label}: ${name}`} title={label}>
        <Avatar name={name} size="sm" decorative />
        <span className="au-account-text" aria-hidden="true"><strong><bdi>{name}</bdi></strong><small><bdi>{s.org?.name}</bdi></small></span>
      </button>
    ) : (
      <IconButton {...p} label={label} outline><Icon name="globe" /></IconButton>
    )}>
      {ready && (
        <>
          <h3>{t("signedInAs")}</h3>
          <div className="au-menu-text"><bdi>{s.me?.full_name}</bdi><br /><bdi>{s.me?.email}</bdi><br />{t("org")}: <bdi>{s.org?.name}</bdi><br />{t("role")}: {s.role}</div>
          <div className="au-field au-only-mobile-block"><OrgSelect /></div>
        </>
      )}
      {!prefsInline && <><h3>{t("preferences")}</h3><div className="au-prefs"><Preferences /></div></>}
      {ready && <button type="button" className="au-menu-item" onClick={() => void s.logout()}><Icon name="logout" />{t("logout")}</button>}
    </Popover>
  );
}

export function CommandBar({ crumbs, onOpenPalette, onOpenAssistant, onToggleSidebar, onOpenMobile, ready, collapsed, mobileOpen }: {
  crumbs: Crumb[]; onOpenPalette: () => void; onOpenAssistant: () => void; onToggleSidebar: () => void; onOpenMobile: () => void; ready: boolean; collapsed: boolean; mobileOpen: boolean;
}) {
  const s = useSession();
  const { t } = s;
  const prefsInline = useMediaQuery(PREFS_INLINE_QUERY);
  return (
    <header className="au-header" aria-label={t("commandBar")}>
      <div className="au-bar">
        <IconButton label={t("openMenu")} className="au-only-mobile" aria-controls="au-sidebar" aria-expanded={mobileOpen} onClick={onOpenMobile}><Icon name="menu" /></IconButton>
        <IconButton label={t("toggleSidebar")} className="au-only-desktop au-collapse-btn" aria-controls="au-sidebar" aria-expanded={!collapsed} onClick={onToggleSidebar}>
          <Icon name="chevronsLeft" className="au-chev-flip au-mirror" />
        </IconButton>
        <Link href="/enterprise" className="au-brand" aria-label={`${t("brand")} - ${t("nav_overview")}`}>
          <span className="au-brand-mark" aria-hidden="true"><Icon name="logo" size={16} /></span><span className="au-brand-text">{t("brand")}</span>
        </Link>
        <div className="au-header-spacer" />
        <button type="button" className="au-searchbtn" onClick={onOpenPalette} aria-label={t("searchOpen")} title={t("searchOpen")} aria-haspopup="dialog" aria-keyshortcuts="Control+K Meta+K">
          <Icon name="search" /><span>{t("searchPlaceholder")}</span><kbd className="au-kbd" aria-hidden="true">Ctrl K</kbd>
        </button>
        <div className="au-header-tools">
          <Health />
          {ready && <IconButton label={t("AST_open")} outline aria-haspopup="dialog" onClick={onOpenAssistant}><Icon name="model" /></IconButton>}
          {ready && <Notifications />}
          {prefsInline && <Preferences />}
          <Account ready={ready} prefsInline={prefsInline} />
        </div>
      </div>
      <div className="au-context">
        <Breadcrumbs items={crumbs} label={t("breadcrumbs")} />
        {ready && <div className="au-ctx"><OrgSelect /><Badge tone="neutral" title={t("role")}>{s.role}</Badge></div>}
      </div>
    </header>
  );
}
