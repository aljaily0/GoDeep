import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { FORBIDDEN, PAIRINGS, contrastRatio, evaluate } from "../tokens/contrast";
import { colors } from "../tokens/tokens";

describe("WCAG contrast", () => {
  it("computes known reference ratios", () => {
    expect(contrastRatio("#000000", "#FFFFFF")).toBeCloseTo(21, 1);
    expect(contrastRatio("#777777", "#FFFFFF")).toBeCloseTo(4.48, 1);
  });
  it.each(PAIRINGS.map((p) => [p.where, p] as const))("%s meets AA for its use", (_w, p) => {
    const e = evaluate(p);
    expect(e.ratio, `${p.fg} on ${p.bg}`).toBeGreaterThanOrEqual(e.required);
  });
  it.each(FORBIDDEN.map((p) => [p.where, p] as const))("%s really fails AA (so it stays forbidden)", (_w, p) => {
    expect(evaluate(p).pass).toBe(false);
  });
  it("tokens.ts and tokens.css agree on every colour", () => {
    const css = readFileSync(new URL("../tokens/tokens.css", import.meta.url), "utf8").toLowerCase();
    for (const [name, hex] of Object.entries(colors)) expect(css, name).toContain(hex.toLowerCase());
  });
});
