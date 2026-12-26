"use client";
import type { ReactNode } from "react";
import { PageHeader } from "../../_design-system/components/Header";
import { Button } from "../../_design-system/components/Button";
import { formatNumber } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import type { Segment } from "./figures";
import "./centers.css";

export interface Figure { id: string; label: string; value: ReactNode; foot?: ReactNode; tone?: "success" | "warning" | "error" | "info" }

/** Center header: name, what the center is for, its actions, and the few figures that matter there. */
export function CenterHeader({ title, purpose, figures, figuresLabel, note, children }: {
  title: string; purpose: string; figures?: Figure[]; figuresLabel?: string; note?: ReactNode; children?: ReactNode;
}) {
  return (
    <header className="ct-head">
      <PageHeader title={title} description={purpose}>{children}</PageHeader>
      {figures && figures.length > 0 && (
        <section aria-label={figuresLabel ?? title}>
          <dl className="ct-figures">
            {figures.map((f) => (
              <div key={f.id} className={`ct-figure${f.tone ? ` ct-figure--${f.tone}` : ""}`}>
                <dt>{f.label}</dt><dd>{f.value}{f.foot && <small>{f.foot}</small>}</dd>
              </div>))}
          </dl>
        </section>
      )}
      {note && <p className="au-note" role="status">{note}</p>}
    </header>
  );
}

/** Primary view with a side detail column; stacks below 960px (the primary view first). */
export function CenterSplit({ children, aside, asideLabel }: { children: ReactNode; aside: ReactNode; asideLabel: string }) {
  return (
    <div className="ct-split">
      <div className="ct-primary">{children}</div>
      <aside className="ct-aside" aria-label={asideLabel}>{aside}</aside>
    </div>
  );
}

export function SidePanel({ id, title, hint, children }: { id: string; title: string; hint?: string; children: ReactNode }) {
  return (
    <section className="ct-panel" aria-labelledby={id}>
      <h2 id={id}>{title}</h2>
      {hint && <p className="au-note">{hint}</p>}
      {children}
    </section>
  );
}

/** Proportion bar with a text legend (the legend carries the information; colour is secondary). */
export function Distribution({ segments, label, name }: { segments: Segment[]; label: string; name: (key: string) => string }) {
  const { lang } = useSession();
  return (
    <div className="ct-dist" role="group" aria-label={label}>
      <div className="ct-dist-bar" aria-hidden="true">
        {segments.filter((s) => s.count > 0).map((s) => <span key={s.key} className={`ct-seg ct-seg--${s.key}`} style={{ flexGrow: s.count }} />)}
      </div>
      <ul className="ct-dist-legend">
        {segments.map((s) => <li key={s.key}><span className={`ct-dot ct-seg--${s.key}`} aria-hidden="true" />{name(s.key)} <strong>{formatNumber(lang, s.count)}</strong>{s.count > 0 && <span className="au-note"> {formatNumber(lang, s.pct)}%</span>}</li>)}
      </ul>
    </div>
  );
}

/** Shown when the automatic load stopped at its cap: say so and let the user continue (the server has more rows). */
export function BeyondCap({ capped, loaded, onMore }: { capped: boolean; loaded: number; onMore: () => void }) {
  const { t, lang } = useSession();
  if (!capped) return null;
  return (
    <div className="au-loadmore">
      <span role="status">{t("bz_moreOnServer", { n: formatNumber(lang, loaded) })}</span>
      <Button size="sm" onClick={onMore}>{t("loadMore")}</Button>
    </div>
  );
}
