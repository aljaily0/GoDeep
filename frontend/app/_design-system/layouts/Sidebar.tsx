"use client";
import Link from "next/link";
import { useState } from "react";
import type { KeyboardEvent } from "react";
import { Icon } from "../components/Icon";
import { IconButton } from "../components/Button";
import type { IconName } from "../components/Icon";
import { navKeyTarget } from "./shell-logic";

export interface SidebarItem { id: string; label: string; href: string; icon: IconName; active: boolean; badge?: string; unavailable?: boolean }
export interface SidebarGroup { id: string; label: string; icon: IconName; items: SidebarItem[] }

/** Arrow keys, Home and End move between the visible group buttons and links; Tab keeps working as usual. */
function onNavKeyDown(e: KeyboardEvent<HTMLElement>) {
  const list = Array.from(e.currentTarget.querySelectorAll<HTMLElement>("button.au-nav-grouphead, a.au-nav-link"))
    .filter((el) => el.getClientRects().length > 0);
  const next = navKeyTarget(list.length, list.indexOf(e.target as HTMLElement), e.key);
  if (next === null) return;
  e.preventDefault();
  list[next].focus();
}

/**
 * Grouped navigation: groups (collapsible, aria-expanded) -> links. aria-current marks the active page.
 * In rail mode labels are hidden visually; each link keeps its accessible name via aria-label and a tooltip (title),
 * and group buttons become plain separators (a rail has nothing to expand).
 * Unavailable items stay listed and are marked (badge; a dot on the icon in the rail).
 */
export function Sidebar({ groups, onNavigate, collapsed, label, onClose, closeLabel }: { groups: SidebarGroup[]; onNavigate?: () => void; collapsed: boolean; label: string; onClose?: () => void; closeLabel?: string }) {
  const [closed, setClosed] = useState<Record<string, boolean>>({});
  return (
    <nav aria-label={label} onKeyDown={onNavKeyDown}>
      {onClose && closeLabel && (
        <div className="au-sidebar-head">
          <span aria-hidden="true">{label}</span>
          <IconButton label={closeLabel} outline onClick={onClose}><Icon name="close" /></IconButton>
        </div>
      )}
      {groups.map((g) => {
        const open = collapsed || !closed[g.id];
        const listId = `nav-${g.id}`;
        return (
          <div key={g.id} className="au-nav-group">
            {collapsed ? (
              <div className="au-nav-railhead" aria-hidden="true" title={g.label} />
            ) : (
              <button type="button" className="au-nav-grouphead" aria-expanded={open} aria-controls={listId}
                onClick={() => setClosed((c) => ({ ...c, [g.id]: !c[g.id] }))}>
                <Icon name={g.icon} /><span className="au-gl au-nav-label">{g.label}</span><Icon name="chevronDown" size={14} className="au-chev" />
              </button>
            )}
            <ul id={listId} className="au-nav-list" hidden={!open} aria-label={g.label}>
              {g.items.map((it) => {
                const name = it.badge ? `${it.label} (${it.badge})` : it.label;
                return (
                  <li key={it.id}>
                    <Link href={it.href} className="au-nav-link" aria-current={it.active ? "page" : undefined}
                      aria-label={collapsed ? name : undefined} title={collapsed ? name : undefined}
                      data-unavailable={it.unavailable || undefined} onClick={onNavigate}>
                      <Icon name={it.icon} /><span className="au-nav-label">{it.label}</span>
                      {it.badge && <span className={`au-badge au-badge--${it.unavailable ? "warning" : "neutral"}`}>{it.badge}</span>}
                    </Link>
                  </li>
                );
              })}
            </ul>
          </div>
        );
      })}
    </nav>
  );
}
