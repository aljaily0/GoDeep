import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
// Side-effect import (empty in vitest): makes tokens.css a tracked input of this test's evidence.
import "../tokens/tokens.css";
import { FORBIDDEN, PAIRINGS, contrastRatio, evaluate, flatten } from "../tokens/contrast";
import { themes } from "../tokens/tokens";

const css = readFileSync(new URL("../tokens/tokens.css", import.meta.url), "utf8");

/** Declarations of the rule that starts with `selector {` at the start of a line (leading spaces allowed). */
function block(selector: string): Record<string, string> {
  const start = css.split("\n").findIndex((l) => l.trim() === `${selector} {`);
  expect(start, selector).toBeGreaterThanOrEqual(0);
  const body = css.split("\n").slice(start + 1);
  const end = body.findIndex((l) => l.trim() === "}");
  return Object.fromEntries(body.slice(0, end).map((l) => {
    const m = /^\s*--au-([\w-]+): (.*);$/.exec(l);
    expect(m, l).not.toBeNull();
    return [m![1], m![2]];
  }));
}

describe("WCAG contrast", () => {
  it("computes known reference ratios", () => {
    expect(contrastRatio("#000000", "#FFFFFF")).toBeCloseTo(21, 1);
    expect(contrastRatio("#777777", "#FFFFFF")).toBeCloseTo(4.48, 1);
    expect(flatten("rgba(0,0,0,.5)", "#FFFFFF")).toBe("#808080");
  });
  it("covers both themes equally", () => {
    const count = (n: string) => PAIRINGS.filter((p) => p.where.startsWith(n)).length;
    expect(count("dark:")).toBeGreaterThan(100);
    expect(count("light:")).toBe(count("dark:"));
  });
  it.each(PAIRINGS.map((p) => [p.where, p] as const))("%s meets AA for its use", (_w, p) => {
    const e = evaluate(p);
    expect(e.ratio, `${p.fg} on ${p.bg}`).toBeGreaterThanOrEqual(e.required);
  });
  it.each(FORBIDDEN.map((p) => [p.where, p] as const))("%s really fails AA (so it stays forbidden)", (_w, p) => {
    expect(evaluate(p).pass).toBe(false);
  });
});

describe("tokens.css and tokens.ts agree", () => {
  it.each([
    ["dark", ":root", themes.dark],
    ["light", ':root[data-theme="light"]', themes.light],
    ["light", ':root:not([data-theme="dark"])', themes.light],
  ] as const)("%s block %s", (name, selector, expected) => {
    expect(block(selector)).toEqual({ "color-scheme": name, ...expected });
  });
  it("applies the system default only when the system prefers light", () => {
    expect(css).toMatch(/@media \(prefers-color-scheme: light\) \{\s*:root:not\(\[data-theme="dark"\]\) \{/);
  });
  it("disables motion for reduced-motion users", () => {
    expect(css).toMatch(/prefers-reduced-motion: reduce\)[^}]*--au-dur-fast: 0ms; --au-dur-base: 0ms; --au-dur-slow: 0ms;/);
  });
});
