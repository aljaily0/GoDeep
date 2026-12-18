"use client";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { Icon } from "./Icon";
import { filterCommands, reducePaletteKey } from "./palette-logic";
import type { Command } from "./palette-logic";

export interface CommandPaletteProps {
  open: boolean;
  onClose: () => void;
  commands: Command[];
  labels: { title: string; placeholder: string; empty: string; hintNavigate: string; hintSelect: string; hintClose: string };
}

/** Combobox/listbox command palette. Ctrl/Cmd+K is bound by the shell (see isPaletteShortcut). */
export function CommandPalette({ open, onClose, commands, labels }: CommandPaletteProps) {
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLUListElement>(null);
  const baseId = useId();
  const list = useMemo(() => filterCommands(commands, query), [commands, query]);

  useEffect(() => {
    if (!open) return;
    setQuery(""); setIndex(0);
    const previous = document.activeElement as HTMLElement | null;
    inputRef.current?.focus();
    return () => { previous?.focus?.(); };
  }, [open]);
  useEffect(() => { setIndex(0); }, [query]);
  useEffect(() => { listRef.current?.querySelector('[aria-selected="true"]')?.scrollIntoView?.({ block: "nearest" }); }, [index, open]);

  if (!open) return null;
  const optId = (i: number) => `${baseId}-opt-${i}`;
  const run = (c: Command) => { if (c.disabled) return; onClose(); c.run(); };

  let lastGroup = "";
  return (
    <div className="au-palette-overlay" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="au-palette" role="dialog" aria-modal="true" aria-label={labels.title}
        onKeyDown={(e) => {
          if (e.key === "Tab") { e.preventDefault(); return; } // focus stays in the input; selection uses arrows
          const out = reducePaletteKey(e.key, index, list);
          if (out.preventDefault) e.preventDefault();
          if (e.key === "Escape") e.stopPropagation();
          setIndex(out.index);
          if (out.action === "close") onClose();
          if (out.action === "run") run(list[out.index]);
        }}>
        <input ref={inputRef} className="au-palette-input" role="combobox" aria-expanded="true" aria-controls={`${baseId}-list`}
          aria-autocomplete="list" aria-activedescendant={list.length ? optId(index) : undefined} aria-label={labels.placeholder}
          placeholder={labels.placeholder} value={query} onChange={(e) => setQuery(e.target.value)} autoComplete="off" spellCheck={false} />
        <ul id={`${baseId}-list`} ref={listRef} className="au-palette-list" role="listbox" aria-label={labels.title}>
          {list.length === 0 && <li className="au-palette-group" role="presentation">{labels.empty}</li>}
          {list.map((c, i) => {
            const head = c.group !== lastGroup ? (lastGroup = c.group) : null;
            return [
              head && <li key={`g-${head}`} className="au-palette-group" role="presentation">{head}</li>,
              <li key={c.id} id={optId(i)} role="option" aria-selected={i === index} aria-disabled={c.disabled || undefined}
                className="au-palette-item" onMouseMove={() => setIndex(i)} onClick={() => run(c)}>
                {c.icon && <Icon name={c.icon} />}<span>{c.label}</span>{c.badge && <span className="au-badge au-badge--warning">{c.badge}</span>}
              </li>,
            ];
          })}
        </ul>
        <div className="au-palette-foot" aria-hidden="true">
          <span><kbd className="au-kbd">↑</kbd> <kbd className="au-kbd">↓</kbd> {labels.hintNavigate}</span>
          <span><kbd className="au-kbd">Enter</kbd> {labels.hintSelect}</span>
          <span><kbd className="au-kbd">Esc</kbd> {labels.hintClose}</span>
        </div>
      </div>
    </div>
  );
}
