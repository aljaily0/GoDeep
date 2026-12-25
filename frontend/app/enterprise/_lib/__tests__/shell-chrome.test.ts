import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { MOBILE_MAX, PREFS_INLINE_MIN, TABLET_MAX, drawerReducer, initialCollapsed, isRail, navKeyTarget } from "../../../_design-system/layouts/shell-logic";
import { isPaletteShortcut } from "../../../_design-system/components/palette-logic";
import { DICTS } from "../i18n";

describe("sidebar state", () => {
  it("prefers the saved choice, otherwise starts as a rail on tablets", () => {
    expect(initialCollapsed("1", false)).toBe(true);
    expect(initialCollapsed("0", true)).toBe(false);
    expect(initialCollapsed(null, true)).toBe(true);
    expect(initialCollapsed("junk", false)).toBe(false);
  });
  it("never uses the rail on mobile", () => {
    expect(isRail(true, false)).toBe(true);
    expect(isRail(true, true)).toBe(false);
    expect(isRail(false, false)).toBe(false);
  });
});

describe("mobile drawer", () => {
  it("opens, and closes on close, Escape, navigation and the palette shortcut", () => {
    expect(drawerReducer(false, { type: "open" })).toBe(true);
    for (const type of ["close", "escape", "navigate", "shortcut"] as const) expect(drawerReducer(true, { type })).toBe(false);
  });
  it("closes when the viewport becomes desktop and never opens by resizing", () => {
    expect(drawerReducer(true, { type: "viewport", mobile: false })).toBe(false);
    expect(drawerReducer(true, { type: "viewport", mobile: true })).toBe(true);
    expect(drawerReducer(false, { type: "viewport", mobile: true })).toBe(false);
  });
});

describe("keyboard", () => {
  it("moves through navigation with arrows, Home and End", () => {
    expect(navKeyTarget(3, 2, "ArrowDown")).toBe(0);
    expect(navKeyTarget(3, 0, "ArrowUp")).toBe(2);
    expect(navKeyTarget(3, 1, "Home")).toBe(0);
    expect(navKeyTarget(3, 1, "End")).toBe(2);
    expect(navKeyTarget(3, 1, "Tab")).toBeNull();
    expect(navKeyTarget(3, -1, "ArrowDown")).toBeNull();
  });
  it("opens the palette with Ctrl/Cmd+K only", () => {
    expect(isPaletteShortcut({ key: "k", ctrlKey: true, metaKey: false })).toBe(true);
    expect(isPaletteShortcut({ key: "K", ctrlKey: false, metaKey: true })).toBe(true);
    expect(isPaletteShortcut({ key: "k", ctrlKey: false, metaKey: false })).toBe(false);
  });
});

describe("shell stylesheet and strings", () => {
  const css = readFileSync(resolve(__dirname, "../../../_design-system/layouts/shell.css"), "utf8");
  it("uses the same breakpoints as the logic", () => {
    for (const q of [`(max-width: ${MOBILE_MAX}px)`, `(max-width: ${TABLET_MAX}px)`, `(min-width: ${PREFS_INLINE_MIN}px)`]) expect(css).toContain(`@media ${q}`);
  });
  it("positions with logical properties only", () => {
    expect(css).not.toMatch(/(^|[;{\s])(left|right|margin-left|margin-right|padding-left|padding-right|border-left|border-right)\s*:/);
  });
  it("labels the theme, language and palette controls in both languages; search is described as navigation only", () => {
    for (const k of ["preferences", "themeGroup", "themeSystem", "themeLight", "themeDark", "langGroup", "cmdTheme", "searchOpen"]) {
      expect(DICTS.ar[k]).toBeTruthy(); expect(DICTS.en[k]).toBeTruthy();
    }
    expect(DICTS.en.searchOpen).toMatch(/no data search/);
  });
});
