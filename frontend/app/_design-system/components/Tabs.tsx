"use client";
import { useId, useRef } from "react";
import type { ReactNode } from "react";
import { nextTabIndex } from "./tabs-logic";

export interface TabItem { id: string; label: string; /** Optional count shown in a small pill. */ count?: number | string }

/**
 * WAI-ARIA tabs (automatic activation): tablist + tab buttons with roving tabindex, Arrow/Home/End keys (mirrored in RTL).
 * Pair each tab with <TabPanel>. Panels get ids derived from `idBase` so tab/panel are linked both ways.
 */
export function Tabs({ tabs, value, onChange, label, dir, idBase }: { tabs: TabItem[]; value: string; onChange: (id: string) => void; label: string; dir: "rtl" | "ltr"; idBase: string }) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);
  const current = Math.max(0, tabs.findIndex((t) => t.id === value));
  return (
    <div className="au-tabs" role="tablist" aria-label={label}
      onKeyDown={(e) => {
        const n = nextTabIndex(tabs.length, current, e.key, dir);
        if (n === null) return;
        e.preventDefault(); onChange(tabs[n].id); refs.current[n]?.focus();
      }}>
      {tabs.map((t, i) => (
        <button key={t.id} ref={(el) => { refs.current[i] = el; }} type="button" role="tab" id={`${idBase}-tab-${t.id}`}
          aria-selected={t.id === value} aria-controls={`${idBase}-panel-${t.id}`} tabIndex={t.id === value ? 0 : -1}
          className="au-tab" onClick={() => onChange(t.id)}>
          {t.label}{t.count !== undefined && <span className="au-tab-count">{t.count}</span>}
        </button>
      ))}
    </div>
  );
}

export function TabPanel({ idBase, id, active, children }: { idBase: string; id: string; active: boolean; children: ReactNode }) {
  return <div role="tabpanel" id={`${idBase}-panel-${id}`} aria-labelledby={`${idBase}-tab-${id}`} hidden={!active} className="au-tabpanel" tabIndex={0}>{active ? children : null}</div>;
}

/** Stable id base for a Tabs instance. */
export function useTabsId() { return useId().replace(/:/g, ""); }
