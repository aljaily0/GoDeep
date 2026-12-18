import Link from "next/link";
import type { ReactNode } from "react";
import { Icon } from "./Icon";
import type { Tone } from "./Badge";

export interface MetricCardProps {
  label: string;
  /** Pre-formatted value (callers use Intl). */
  value: ReactNode;
  /** Optional second line (e.g. "latest 200 only"). */
  foot?: ReactNode;
  /** Drill-down target; the whole card becomes a link. */
  href?: string;
  tone?: Exclude<Tone, "neutral" | "accent">;
  /** loading/error/unavailable render the state text in place of the value instead of a number. */
  state?: "ready" | "loading" | "error" | "unavailable" | "forbidden";
  stateText?: string;
  /** Text for the drill-down hint, used as accessible description. */
  linkHint?: string;
}

export function MetricCard({ label, value, foot, href, tone, state = "ready", stateText, linkHint }: MetricCardProps) {
  const ready = state === "ready";
  const body = (
    <>
      <span className="au-metric-label"><span>{label}</span>{href && <Icon name="chevronRight" size={14} className="au-mirror" />}</span>
      {ready ? <span className="au-metric-value">{value}</span>
        : state === "loading" ? <span className="au-skeleton" style={{ height: 36, width: "55%" }} role="status" aria-label={stateText} />
        : <span className="au-metric-value au-metric-value--text">{stateText ?? "—"}</span>}
      {foot && <span className="au-metric-foot">{foot}</span>}
    </>
  );
  const cls = `au-metric${ready && tone ? ` au-metric--${tone}` : ""}`;
  return href ? <Link href={href} className={cls} aria-label={linkHint ? `${label}: ${linkHint}` : undefined}>{body}</Link> : <div className={cls}>{body}</div>;
}
