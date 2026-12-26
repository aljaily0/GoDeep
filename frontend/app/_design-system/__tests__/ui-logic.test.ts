import { describe, expect, it } from "vitest";
import { TONE_ICON, initials, segmentKeyTarget, stepStates } from "../components/ui-logic";

describe("avatar initials", () => {
  it("takes first and last word, any script", () => {
    expect(initials("ada lovelace")).toBe("A\u200CL");
    expect(initials("  Grace  ")).toBe("G");
    expect(initials("\u0645\u062D\u0645\u062F \u0627\u0644\u0639\u0644\u064A")).toBe("\u0645\u200C\u0639");
    expect(initials("   ")).toBe("?");
  });
});

describe("status tones", () => {
  it("gives every tone its own shape", () => {
    expect(new Set(Object.values(TONE_ICON)).size).toBe(Object.keys(TONE_ICON).length);
  });
});

describe("segmented control keyboard", () => {
  const none = [false, false, false];
  it("moves and wraps; RTL mirrors horizontal arrows only", () => {
    expect(segmentKeyTarget(none, 2, "ArrowRight", "ltr")).toBe(0);
    expect(segmentKeyTarget(none, 0, "ArrowLeft", "ltr")).toBe(2);
    expect(segmentKeyTarget(none, 0, "ArrowLeft", "rtl")).toBe(1);
    expect(segmentKeyTarget(none, 0, "ArrowRight", "rtl")).toBe(2);
    expect(segmentKeyTarget(none, 0, "ArrowDown", "rtl")).toBe(1);
    expect(segmentKeyTarget(none, 1, "ArrowUp", "rtl")).toBe(0);
  });
  it("skips disabled options; Home/End go to the enabled ends", () => {
    const d = [true, false, true, false, true];
    expect(segmentKeyTarget(d, 1, "ArrowRight", "ltr")).toBe(3);
    expect(segmentKeyTarget(d, 3, "Home", "ltr")).toBe(1);
    expect(segmentKeyTarget(d, 1, "End", "ltr")).toBe(3);
  });
  it("ignores other keys and fully disabled groups", () => {
    expect(segmentKeyTarget(none, 0, "Enter", "ltr")).toBeNull();
    expect(segmentKeyTarget([true, true], 0, "ArrowRight", "ltr")).toBeNull();
  });
});

describe("journey step states", () => {
  const ids = ["a", "b", "c"];
  it("marks earlier steps done and later ones upcoming", () => {
    expect(stepStates(ids, "b")).toEqual(["done", "current", "upcoming"]);
    expect(stepStates(ids, "b", "failed")).toEqual(["done", "failed", "upcoming"]);
    expect(stepStates(ids, "c", "done")).toEqual(["done", "done", "done"]);
  });
  it("never invents progress for an unknown position", () => {
    expect(stepStates(ids, null)).toEqual(["upcoming", "upcoming", "upcoming"]);
    expect(stepStates(ids, "zzz")).toEqual(["upcoming", "upcoming", "upcoming"]);
  });
});
