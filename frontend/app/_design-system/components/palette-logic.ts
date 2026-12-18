/** Pure logic for the command palette (kept free of React so it is unit-testable without a DOM). */
import type { IconName } from "./Icon";

export interface Command {
  id: string;
  label: string;
  /** Extra searchable text (English/Arabic aliases, path). */
  keywords?: string;
  group: string;
  icon?: IconName;
  badge?: string;
  disabled?: boolean;
  run: () => void;
}

/** Lower-case, strip Arabic diacritics/tatweel and unify a few letter variants so "الموافقات" matches loosely. */
export function normalize(s: string): string {
  return s.normalize("NFKD").replace(/[ً-ٰٟـ]/g, "").replace(/[أإآ]/g, "ا").replace(/ى/g, "ي").replace(/ة/g, "ه").toLowerCase().trim();
}

export function filterCommands(cmds: Command[], query: string): Command[] {
  const q = normalize(query);
  if (!q) return cmds;
  const terms = q.split(/\s+/);
  return cmds.filter((c) => { const hay = normalize(`${c.label} ${c.keywords ?? ""} ${c.group}`); return terms.every((t) => hay.includes(t)); });
}

export type PaletteKey = "ArrowDown" | "ArrowUp" | "Home" | "End" | "Enter" | "Escape" | string;
export interface PaletteOutcome { index: number; action: "none" | "close" | "run"; preventDefault: boolean }

/** ArrowDown/Up wrap around; Home/End jump; Enter runs the active enabled command; Escape closes. */
export function reducePaletteKey(key: PaletteKey, index: number, list: Command[]): PaletteOutcome {
  const n = list.length;
  switch (key) {
    case "ArrowDown": return { index: n ? (index + 1) % n : 0, action: "none", preventDefault: true };
    case "ArrowUp": return { index: n ? (index - 1 + n) % n : 0, action: "none", preventDefault: true };
    case "Home": return { index: 0, action: "none", preventDefault: true };
    case "End": return { index: Math.max(0, n - 1), action: "none", preventDefault: true };
    case "Escape": return { index, action: "close", preventDefault: true };
    case "Enter": return { index, action: n && !list[index]?.disabled ? "run" : "none", preventDefault: true };
    default: return { index, action: "none", preventDefault: false };
  }
}

/** Global shortcut test: Ctrl+K or Cmd+K. */
export function isPaletteShortcut(e: { key: string; ctrlKey: boolean; metaKey: boolean; altKey?: boolean }): boolean {
  return (e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "k";
}
