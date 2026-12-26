"use client";
import { useRef } from "react";
import { Icon } from "./Icon";
import type { IconName } from "./Icon";
import { segmentKeyTarget } from "./ui-logic";

export interface SegmentOption<T extends string> {
  value: T;
  label: string;
  icon?: IconName;
  /** Show the icon alone; `label` stays the accessible name. */
  iconOnly?: boolean;
  disabled?: boolean;
  /** Language of the label when it differs from the page (e.g. a language autonym). */
  lang?: string;
}

/** Single choice among a few options: WAI-ARIA radiogroup with roving tabindex. */
export function SegmentedControl<T extends string>({ options, value, onChange, label, dir }: {
  options: SegmentOption<T>[]; value: T; onChange: (value: T) => void; label: string; dir: "rtl" | "ltr";
}) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);
  const selected = options.findIndex((o) => o.value === value);
  const tabStop = selected >= 0 ? selected : options.findIndex((o) => !o.disabled);
  return (
    <div className="au-segmented" role="radiogroup" aria-label={label}
      onKeyDown={(e) => {
        const next = segmentKeyTarget(options.map((o) => !!o.disabled), tabStop, e.key, dir);
        if (next === null) return;
        e.preventDefault(); onChange(options[next].value); refs.current[next]?.focus();
      }}>
      {options.map((o, i) => (
        <button key={o.value} ref={(el) => { refs.current[i] = el; }} type="button" role="radio" className="au-segment"
          aria-checked={o.value === value} aria-label={o.iconOnly ? o.label : undefined} title={o.iconOnly ? o.label : undefined}
          tabIndex={i === tabStop ? 0 : -1} disabled={o.disabled} lang={o.lang} onClick={() => onChange(o.value)}>
          {o.icon && <Icon name={o.icon} size={16} />}
          {!o.iconOnly && <span>{o.label}</span>}
        </button>
      ))}
    </div>
  );
}
