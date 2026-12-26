import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { CC_AR, CC_EN } from "../i18n-command";

const placeholders = (s: string) => (s.match(/\{\w+\}/g) ?? []).sort();
const source = (rel: string) => readFileSync(new URL(rel, import.meta.url), "utf8");

describe("command center dictionary", () => {
  it("has identical CC_ keys and placeholders in Arabic and English", () => {
    expect(Object.keys(CC_AR).sort()).toEqual(Object.keys(CC_EN).sort());
    expect(Object.keys(CC_EN).every((k) => k.startsWith("CC_"))).toBe(true);
    for (const k of Object.keys(CC_EN)) expect(placeholders(CC_AR[k]), k).toEqual(placeholders(CC_EN[k]));
  });
  it("defines every literal CC_ key the Command Center uses", () => {
    const used = ["../command-center.ts", "../../page.tsx", "../../_command/CommandCenter.tsx", "../../_command/blocks.tsx"]
      .flatMap((f) => source(f).match(/CC_[a-z][A-Za-z0-9_]*[A-Za-z0-9](?=["`])/g) ?? []);
    expect(used.length).toBeGreaterThan(20);
    expect(used.filter((k) => !(k in CC_EN))).toEqual([]);
  });
});
