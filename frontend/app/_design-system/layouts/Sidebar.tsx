"use client";
import Link from "next/link";
import { useState } from "react";
import { Icon } from "../components/Icon";
import { IconButton } from "../components/Button";
import type { IconName } from "../components/Icon";

export interface SidebarItem { id: string; label: string; href: string; icon: IconName; active: boolean; badge?: string; unavailable?: boolean }
export interface SidebarGroup { id: string; label: string; icon: IconName; items: SidebarItem[] }

/**
 * Hierarchical navigation: groups (collapsible, aria-expanded) -> links. aria-current marks the active page.
 * In rail mode (CSS data-collapsed on the shell) labels are hidden visually; each link keeps an accessible name via
 * aria-label so the rail stays usable by screen readers and has a tooltip (title).
 */
export function Sidebar({ groups, onNavigate, collapsed, label, onClose, closeLabel }: { groups: SidebarGroup[]; onNavigate?: () => void; collapsed: boolean; label: string; onClose?: () => void; closeLabel?: string }) {
  // Groups that contain only "not available yet" items default to collapsed (unless one is the current page) to keep live
  // centres prominent. A user's explicit toggle always wins.
  const [override, setOverride] = useState<Record<string, boolean>>({});
  const defaultClosed = (g: SidebarGroup) => g.items.every((i) => i.unavailable) && !g.items.some((i) => i.active);
  return (
    <nav aria-label={label}>
      {onClose && closeLabel && (
        <div className="au-sidebar-head">
          <span aria-hidden="true">{label}</span>
          <IconButton label={closeLabel} outline onClick={onClose}><Icon name="close" /></IconButton>
        </div>
      )}
      {groups.map((g) => {
        const isClosed = g.id in override ? override[g.id] : defaultClosed(g);
        const open = collapsed || !isClosed;
        const listId = `nav-${g.id}`;
        return (
          <div key={g.id} className="au-nav-group">
            <button type="button" className="au-nav-grouphead" aria-expanded={open} aria-controls={listId} title={g.label}
              onClick={() => !collapsed && setOverride((c) => ({ ...c, [g.id]: !isClosed }))}>
              <Icon name={g.icon} /><span className="au-gl au-nav-label">{g.label}</span><Icon name="chevronDown" size={14} className="au-chev" />
            </button>
            <ul id={listId} className="au-nav-list" hidden={!open}>
              {g.items.map((it) => (
                <li key={it.id}>
                  <Link href={it.href} className="au-nav-link" aria-current={it.active ? "page" : undefined}
                    aria-label={collapsed ? `${it.label}${it.badge ? ` (${it.badge})` : ""}` : undefined} title={it.label}
                    data-unavailable={it.unavailable || undefined} onClick={onNavigate}>
                    <Icon name={it.icon} /><span className="au-nav-label">{it.label}</span>
                    {it.badge && <span className="au-badge au-badge--warning">{it.badge}</span>}
                  </Link>
                </li>
              ))}
            </ul>
          </div>
        );
      })}
    </nav>
  );
}
