import type { ReactNode } from "react";

export type Tone = "neutral" | "accent" | "success" | "warning" | "error" | "info";

export function Badge({ tone = "neutral", children, title }: { tone?: Tone; children: ReactNode; title?: string }) {
  return <span className={`au-badge au-badge--${tone}`} title={title}>{children}</span>;
}

/**
 * Colour is never the only signal: the dot is decorative and the text label always states the status.
 * `pulse` animates the dot (disabled by prefers-reduced-motion).
 */
export function StatusIndicator({ tone = "neutral", label, pulse }: { tone?: Exclude<Tone, "accent">; label: string; pulse?: boolean }) {
  return <span className={`au-status au-status--${tone}${pulse ? " au-status--pulse" : ""}`}><span className="au-dot" aria-hidden="true" />{label}</span>;
}

/** Maps backend status strings to a tone (shared by tasks, approvals, executions). */
export function toneForStatus(status: string): Tone {
  switch (status) {
    case "completed": case "succeeded": case "granted": case "approved": case "ok": case "ready": return "success";
    case "rejected": case "failed": case "blocked": case "error": return "error";
    case "pending": case "running": case "in_progress": return "warning";
    default: return "neutral";
  }
}
