import { describe, expect, it } from "vitest";
import { nextTabIndex } from "../components/tabs-logic";
import { MAX_TOASTS, addToast, removeToast } from "../components/toast-logic";
import type { ToastItem } from "../components/toast-logic";

describe("tabs keyboard", () => {
  it("LTR: Right = next, Left = previous, wrapping; Home/End", () => {
    expect(nextTabIndex(3, 0, "ArrowRight", "ltr")).toBe(1); expect(nextTabIndex(3, 2, "ArrowRight", "ltr")).toBe(0);
    expect(nextTabIndex(3, 0, "ArrowLeft", "ltr")).toBe(2); expect(nextTabIndex(3, 1, "Home", "ltr")).toBe(0); expect(nextTabIndex(3, 0, "End", "ltr")).toBe(2);
  });
  it("RTL mirrors the arrows", () => {
    expect(nextTabIndex(3, 0, "ArrowLeft", "rtl")).toBe(1); expect(nextTabIndex(3, 0, "ArrowRight", "rtl")).toBe(2);
  });
  it("ignores other keys and empty lists", () => { expect(nextTabIndex(3, 0, "a", "ltr")).toBeNull(); expect(nextTabIndex(0, 0, "ArrowRight", "ltr")).toBeNull(); });
});

describe("toast queue", () => {
  const t = (id: number): ToastItem => ({ id, tone: "info", text: String(id) });
  it("keeps the newest MAX_TOASTS and removes by id", () => {
    let l: ToastItem[] = [];
    for (let i = 1; i <= MAX_TOASTS + 2; i++) l = addToast(l, t(i));
    expect(l.length).toBe(MAX_TOASTS); expect(l[0].id).toBe(3);
    expect(removeToast(l, 3).map((x) => x.id)).toEqual([4, 5, 6]);
  });
});
