"use client";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { Icon } from "../../_design-system/components/Icon";
import { IconButton } from "../../_design-system/components/Button";
import { StatusIndicator } from "../../_design-system/components/Badge";
import { formatDate, formatNumber } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import { useHealth, useNotifications } from "../_lib/use-shell-data";

/** Popover that closes on Escape (returning focus to its trigger) and on outside click. */
function Popover({ label, icon, badge, children, align }: { label: string; icon: ReactNode; badge?: ReactNode; children: ReactNode; align?: "start" }) {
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
    <div className="au-menu" ref={root}>
      <IconButton ref={btn} label={label} outline aria-haspopup="true" aria-expanded={open} onClick={() => setOpen((o) => !o)}>{icon}{badge}</IconButton>
      {open && <div className="au-menu-pop" role="group" aria-label={label} style={align ? { insetInlineEnd: "auto", insetInlineStart: 0 } : undefined}>{children}</div>}
    </div>
  );
}

function Notifications({ enabled }: { enabled: boolean }) {
  const { t, lang } = useSession();
  const n = useNotifications(enabled);
  return (
    <Popover label={t("notifications")} icon={<Icon name="bell" />}
      badge={n.unread > 0 ? <span className="au-count" aria-label={t("notificationsUnread", { n: n.unread })}>{formatNumber(lang, n.unread)}</span> : undefined}>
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

export function CommandBar({ onOpenPalette, onToggleSidebar, onOpenMobile, ready }: { onOpenPalette: () => void; onToggleSidebar: () => void; onOpenMobile: () => void; ready: boolean }) {
  const s = useSession();
  const { t, lang } = s;
  return (
    <header className="au-header" aria-label={t("commandBar")}>
      <IconButton label={t("openMenu")} className="au-only-mobile" aria-controls="au-sidebar" onClick={onOpenMobile}><Icon name="menu" /></IconButton>
      <IconButton label={t("toggleSidebar")} className="au-only-desktop au-collapse-btn" aria-controls="au-sidebar" onClick={onToggleSidebar}>
        <Icon name="chevronsLeft" className="au-chev-flip au-mirror" />
      </IconButton>
      <Link href="/enterprise" className="au-brand" aria-label={`${t("brand")} - ${t("nav_overview")}`}>
        <span className="au-brand-mark" aria-hidden="true"><Icon name="logo" size={16} /></span><span className="au-brand-text">{t("brand")}</span>
      </Link>
      <div className="au-header-spacer" />
      <button type="button" className="au-searchbtn" onClick={onOpenPalette} aria-label={t("searchOpen")} aria-haspopup="dialog">
        <Icon name="search" /><span>{t("searchPlaceholder")}</span><kbd className="au-kbd" aria-hidden="true">Ctrl K</kbd>
      </button>
      <div className="au-header-tools">
        {ready && s.orgs.length > 0 && (
          <label className="au-hide-xs"><span className="au-sr-only">{t("orgSwitch")}</span>
            <select className="au-select" value={s.orgId ?? ""} onChange={(e) => s.setOrg(Number(e.target.value))} title={t("orgSwitch")}>
              {s.orgs.map((o) => <option key={o.id} value={o.id}>{o.name}</option>)}
            </select>
          </label>
        )}
        <Health />
        {ready && <Notifications enabled />}
        <IconButton label={t("language")} outline onClick={() => s.setLang(lang === "ar" ? "en" : "ar")}><Icon name="globe" /></IconButton>
        {ready && (
          <Popover label={t("userMenu")} icon={<Icon name="user" />}>
            <h3>{t("signedInAs")}</h3>
            <div className="au-menu-text">{s.me?.full_name}<br />{s.me?.email}<br />{t("role")}: {s.role}</div>
            <button type="button" className="au-menu-item" onClick={() => void s.logout()}><Icon name="logout" />{t("logout")}</button>
          </Popover>
        )}
      </div>
    </header>
  );
}
