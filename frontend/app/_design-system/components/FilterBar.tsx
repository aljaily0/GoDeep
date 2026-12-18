"use client";
import { useId } from "react";
import type { ReactNode } from "react";
import { Icon } from "./Icon";

/** Container for list filters. `role=search` is intentionally not used (it is not a site search); a labelled group is. */
export function FilterBar({ label, children, summary, actions }: { label: string; children: ReactNode; summary?: ReactNode; actions?: ReactNode }) {
  return (
    <div className="au-filterbar" role="group" aria-label={label}>
      <div className="au-filterbar-row">{children}</div>
      {(summary || actions) && <div className="au-filterbar-foot"><span className="au-filterbar-summary" role="status" aria-live="polite">{summary}</span>{actions}</div>}
    </div>
  );
}

export interface FilterOption { value: string; label: string }
/** Labelled native select (keeps platform behaviour on mobile). */
export function FilterSelect({ label, value, onChange, options, allLabel }: { label: string; value: string; onChange: (v: string) => void; options: FilterOption[]; allLabel: string }) {
  const id = useId();
  return (
    <div className="au-filter">
      <label htmlFor={id}>{label}</label>
      <select id={id} className="au-select au-select--field" value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">{allLabel}</option>
        {options.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
      </select>
    </div>
  );
}

export function FilterSearch({ label, value, onChange, placeholder }: { label: string; value: string; onChange: (v: string) => void; placeholder?: string }) {
  const id = useId();
  return (
    <div className="au-filter au-filter--grow">
      <label htmlFor={id}>{label}</label>
      <div className="au-search"><Icon name="search" /><input id={id} type="search" className="au-input" value={value} placeholder={placeholder ?? ""} onChange={(e) => onChange(e.target.value)} /></div>
    </div>
  );
}

export interface ChipOption { value: string; label: string; count?: number }
/**
 * Single-choice chips (segmented control). Uses aria-pressed buttons: every state is a visible text label with its count,
 * never colour alone. `value === ""` is the "all" chip when `allLabel` is given.
 */
export function FilterChips({ label, value, onChange, options, allLabel }: { label: string; value: string; onChange: (v: string) => void; options: ChipOption[]; allLabel?: ChipOption }) {
  const all = allLabel ? [{ ...allLabel, value: "" }, ...options] : options;
  return (
    <div className="au-chips" role="group" aria-label={label}>
      {all.map((o) => (
        <button key={o.value || "__all"} type="button" className="au-chip" aria-pressed={o.value === value} onClick={() => onChange(o.value)}>
          {o.label}{o.count !== undefined && <span className="au-chip-count">{o.count}</span>}
        </button>
      ))}
    </div>
  );
}
