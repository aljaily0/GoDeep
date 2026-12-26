"use client";
import { useEffect, useRef } from "react";
import type { ReactNode } from "react";
import { FOCUSABLE, trapTarget } from "../components/focus";

export interface AppShellProps {
  dir: "rtl" | "ltr";
  lang: string;
  /** Desktop icon rail. */
  collapsed: boolean;
  /** The off-canvas navigation is open (only meaningful on narrow screens). */
  mobileOpen: boolean;
  skipLabel: string;
  /** Accessible name of the navigation drawer. */
  drawerLabel: string;
  /** false until the saved language has been read; the chrome stays hidden so the SSR default (Arabic) never flashes. */
  langReady?: boolean;
  mainId?: string;
  header: ReactNode;
  sidebar: ReactNode;
  /** Closes the off-canvas sidebar (scrim click, Escape). */
  onCloseDrawer: () => void;
  children: ReactNode;
}

/**
 * Page frame: skip link, sticky command bar, sidebar column (off-canvas drawer on mobile) and the main landmark.
 * While the drawer is open it is modal: focus moves to its close button and is trapped, Escape and the scrim close it,
 * the page does not scroll, and focus returns to the control that opened it.
 */
export function AppShell({ dir, lang, collapsed, mobileOpen, skipLabel, drawerLabel, langReady = true, mainId = "au-main", header, sidebar, onCloseDrawer, children }: AppShellProps) {
  const drawer = useRef<HTMLDivElement>(null);
  const closeRef = useRef(onCloseDrawer); closeRef.current = onCloseDrawer;

  useEffect(() => {
    if (!mobileOpen) return;
    const node = drawer.current;
    if (!node) return;
    const opener = document.activeElement as HTMLElement | null;
    const overflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    // only elements that are actually rendered (links of a collapsed group are not)
    const items = () => Array.from(node.querySelectorAll<HTMLElement>(FOCUSABLE)).filter((el) => el.getClientRects().length > 0);
    (node.querySelector<HTMLElement>(".au-sidebar-head button") ?? items()[0])?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") { closeRef.current(); return; }
      if (e.key !== "Tab") return;
      const list = items();
      const active = list.indexOf(document.activeElement as HTMLElement);
      // focus that escaped the drawer is pulled back in
      const target = active < 0 && list.length ? (e.shiftKey ? list.length - 1 : 0) : trapTarget(list.length, active, e.shiftKey);
      if (target === null || target < 0) return;
      e.preventDefault();
      list[target].focus();
    };
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.body.style.overflow = overflow;
      if (opener && document.contains(opener)) opener.focus();
    };
  }, [mobileOpen]);

  return (
    <div className="aurora au-shell" dir={dir} lang={lang} data-collapsed={collapsed} data-mobile-open={mobileOpen} data-lang-ready={langReady}>
      <a className="au-skip" href={`#${mainId}`}>{skipLabel}</a>
      {header}
      <div className="au-body">
        <div ref={drawer} className="au-sidebar" id="au-sidebar" role={mobileOpen ? "dialog" : undefined}
          aria-modal={mobileOpen || undefined} aria-label={mobileOpen ? drawerLabel : undefined}>{sidebar}</div>
        <div className="au-backdrop" onClick={onCloseDrawer} aria-hidden="true" />
        <main id={mainId} className="au-main" tabIndex={-1}>{children}</main>
      </div>
    </div>
  );
}
