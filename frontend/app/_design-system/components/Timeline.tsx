import type { ReactNode } from "react";
import type { Tone } from "./Badge";

/** A day (or any period) heading followed by its entries. */
export function TimelineGroup({ title, count, children, id }: { title: string; count?: ReactNode; children: ReactNode; id: string }) {
  return (
    <section className="au-tl-group" aria-labelledby={id}>
      <h3 id={id} className="au-tl-day">{title}{count !== undefined && <span className="au-tl-daycount">{count}</span>}</h3>
      <ol className="au-tl">{children}</ol>
    </section>
  );
}

/**
 * One entry. When `onSelect` is given the whole row is a real button (keyboard + screen-reader friendly) that opens the detail.
 * `time` is rendered LTR-isolated so digits/colons never reorder inside RTL text.
 */
export function TimelineItem({ tone = "neutral", time, onSelect, selected, label, children }: { tone?: Exclude<Tone, "accent">; time?: string; onSelect?: () => void; selected?: boolean; label?: string; children: ReactNode }) {
  const body = (
    <>
      {time && <bdi className="au-tl-time" dir="ltr">{time}</bdi>}
      <span className="au-tl-body">{children}</span>
    </>
  );
  return (
    <li className={`au-tl-item au-tl-item--${tone}`}>
      <span className="au-tl-marker" aria-hidden="true" />
      {onSelect
        ? <button type="button" className="au-tl-row" onClick={onSelect} aria-haspopup="dialog" aria-current={selected || undefined} aria-label={label}>{body}</button>
        : <div className="au-tl-row au-tl-row--static">{body}</div>}
    </li>
  );
}
