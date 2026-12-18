"use client";
import { useEffect, useId, useRef } from "react";
import type { ReactNode } from "react";
import { FOCUSABLE, trapTarget } from "./focus";

export interface DialogProps {
  open: boolean;
  onClose: () => void;
  title: string;
  children: ReactNode;
  /** Buttons row (rendered at the end). */
  actions?: ReactNode;
}

/**
 * Modal dialog: role=dialog + aria-modal, labelled by its title, Esc closes, Tab is trapped inside,
 * focus moves in on open and returns to the previously focused element on close. Clicking the backdrop closes.
 */
export function Dialog({ open, onClose, title, children, actions }: DialogProps) {
  const ref = useRef<HTMLDivElement>(null);
  const titleId = useId();
  const closeRef = useRef(onClose); closeRef.current = onClose;

  useEffect(() => {
    if (!open) return;
    const previous = document.activeElement as HTMLElement | null;
    const node = ref.current!;
    const items = () => Array.from(node.querySelectorAll<HTMLElement>(FOCUSABLE));
    (items()[0] ?? node).focus();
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
    return () => { node.removeEventListener("keydown", onKey); previous?.focus?.(); };
  }, [open]);

  if (!open) return null;
  return (
    <div className="au-overlay" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div ref={ref} className="au-dialog" role="dialog" aria-modal="true" aria-labelledby={titleId} tabIndex={-1}>
        <h2 id={titleId}>{title}</h2>
        <div>{children}</div>
        {actions && <div className="au-dialog-actions">{actions}</div>}
      </div>
    </div>
  );
}
