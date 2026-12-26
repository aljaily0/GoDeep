"use client";
import { cloneElement, useId, useState } from "react";
import type { ReactElement } from "react";

/**
 * Supplementary text for a focusable control (never the only accessible name, never interactive content).
 * Shows on hover and keyboard focus, stays while hovered, Esc dismisses (WCAG 1.4.13).
 */
export function Tooltip({ text, children, placement = "top" }: { text: string; children: ReactElement<{ "aria-describedby"?: string }>; placement?: "top" | "bottom" }) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const describedBy = [children.props["aria-describedby"], id].filter(Boolean).join(" ");
  return (
    <span className={`au-tooltip au-tooltip--${placement}`} onMouseEnter={() => setOpen(true)} onMouseLeave={() => setOpen(false)}
      onFocus={() => setOpen(true)} onBlur={() => setOpen(false)}
      onKeyDown={(e) => { if (e.key === "Escape" && open) { e.stopPropagation(); setOpen(false); } }}>
      {cloneElement(children, { "aria-describedby": describedBy })}
      <span role="tooltip" id={id} className="au-tooltip-bubble" hidden={!open}>{text}</span>
    </span>
  );
}
