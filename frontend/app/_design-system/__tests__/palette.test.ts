import { describe, expect, it, vi } from "vitest";
import { filterCommands, isPaletteShortcut, normalize, reducePaletteKey } from "../components/palette-logic";
import type { Command } from "../components/palette-logic";
import { trapTarget } from "../components/focus";

const mk = (id: string, label: string, extra: Partial<Command> = {}): Command => ({ id, label, group: "g", run: vi.fn(), ...extra });
const list = [mk("a", "Tasks"), mk("b", "Approvals"), mk("c", "الموافقات", { keywords: "approvals" }), mk("d", "Soc", { disabled: true })];

describe("command palette logic", () => {
  it("Ctrl/Cmd+K shortcut only", () => {
    expect(isPaletteShortcut({ key: "k", ctrlKey: true, metaKey: false })).toBe(true);
    expect(isPaletteShortcut({ key: "K", ctrlKey: false, metaKey: true })).toBe(true);
    expect(isPaletteShortcut({ key: "k", ctrlKey: false, metaKey: false })).toBe(false);
    expect(isPaletteShortcut({ key: "j", ctrlKey: true, metaKey: false })).toBe(false);
  });
  it("arrows wrap around, Home/End jump", () => {
    expect(reducePaletteKey("ArrowDown", 0, list).index).toBe(1);
    expect(reducePaletteKey("ArrowDown", 3, list).index).toBe(0);
    expect(reducePaletteKey("ArrowUp", 0, list).index).toBe(3);
    expect(reducePaletteKey("Home", 2, list).index).toBe(0);
    expect(reducePaletteKey("End", 0, list).index).toBe(3);
    expect(reducePaletteKey("ArrowDown", 0, list).preventDefault).toBe(true);
  });
  it("Enter runs the active enabled command, ignores disabled and empty lists", () => {
    expect(reducePaletteKey("Enter", 1, list).action).toBe("run");
    expect(reducePaletteKey("Enter", 3, list).action).toBe("none");
    expect(reducePaletteKey("Enter", 0, []).action).toBe("none");
  });
  it("Escape closes; other keys pass through", () => {
    expect(reducePaletteKey("Escape", 2, list).action).toBe("close");
    const o = reducePaletteKey("a", 2, list);
    expect(o).toMatchObject({ action: "none", preventDefault: false, index: 2 });
  });
  it("filters by label, keywords and group; Arabic normalisation", () => {
    expect(filterCommands(list, "appr").map((c) => c.id)).toEqual(["b", "c"]);
    expect(filterCommands(list, "").length).toBe(4);
    expect(filterCommands(list, "zzz")).toEqual([]);
    expect(normalize("المُوَافَقَات")).toBe(normalize("الموافقات"));
    expect(filterCommands(list, "الموافقات").map((c) => c.id)).toEqual(["c"]);
  });
});

describe("focus trap", () => {
  it("wraps Tab at the end and Shift+Tab at the start", () => {
    expect(trapTarget(3, 2, false)).toBe(0);
    expect(trapTarget(3, 0, true)).toBe(2);
    expect(trapTarget(3, -1, true)).toBe(2);
    expect(trapTarget(3, 1, false)).toBeNull();
    expect(trapTarget(0, -1, false)).toBe(-1);
  });
});
