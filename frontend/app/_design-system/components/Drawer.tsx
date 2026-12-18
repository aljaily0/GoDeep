"use client";
import { useEffect, useId, useRef } from "react";
import type { ReactNode } from "react";
import { FOCUSABLE, trapTarget } from "./focus";
import { Icon } from "./Icon";

export interface DrawerProps {
  open: boolean;
  onClose: () => void;
  title: string;
  /** Small line under the title (identifier, status ...). */
  subtitle?: ReactNode;
  /** Accessible name of the close button (required: it is icon-only). */
  closeLabel: string;
  children: ReactNode;
  /** Sticky action row at the end of the drawer. */
  footer?: ReactNode;
  /** md = 480px, lg = 640px on desktop. Mobile is always full width. */
  size?: "md" | "lg";
}

/**
 * Side detail drawer anchored to the inline-end edge (right in LTR, left in RTL; full screen on mobile).
 * Modal: role=dialog + aria-modal, labelled by its title, always has a visible close button, Esc closes,
 * Tab/Shift+Tab are trapped, focus moves into the drawer on open and returns to the opener on close,
 * the page behind does not scroll, and a click on the scrim closes it.
 * A ConfirmDialog opened from inside should be rendered as a SIBLING of the drawer (not a child) so the two traps never nest.
 */
export function Drawer({ open, onClose, title, subtitle, closeLabel, children, footer, size = "md" }: DrawerProps) {
  const ref = useRef<HTMLDivElement>(null);
  const titleId = useId();
  const closeRef = useRef(onClose); closeRef.current = onClose;

  useEffect(() => {
    if (!open) return;
    const previous = document.activeElement as HTMLElement | null;
    const node = ref.current!;
    const items = () => Array.from(node.querySelectorAll<HTMLElement>(FOCUSABLE));
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    node.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") { e.stopPropagation(); closeRef.current(); return; }
      if (e.key !== "Tab") return;
      const list = items();
      const t = trapTarget(list.length, list.indexOf(document.activeElement as HTMLElement), e.shiftKey);
      if (t === null) return;
      e.preventDefault();
      (t === -1 ? node : list[t]).focus();
    };
    node.addEventListener("keydown", onKey);
    return () => { node.removeEventListener("keydown", onKey); document.body.style.overflow = prevOverflow; previous?.focus?.(); };
  }, [open]);

  if (!open) return null;
  return (
    <div className="au-drawer-scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div ref={ref} className={`au-drawer au-drawer--${size}`} role="dialog" aria-modal="true" aria-labelledby={titleId} tabIndex={-1}>
        <header className="au-drawer-head">
          <div className="au-drawer-titles">
            <h2 id={titleId}>{title}</h2>
            {subtitle && <div className="au-drawer-sub">{subtitle}</div>}
          </div>
          <button type="button" className="au-icon-btn au-icon-btn--outline" aria-label={closeLabel} title={closeLabel} onClick={onClose}><Icon name="close" /></button>
        </header>
        <div className="au-drawer-body">{children}</div>
        {footer && <footer className="au-drawer-foot">{footer}</footer>}
      </div>
    </div>
  );
}
