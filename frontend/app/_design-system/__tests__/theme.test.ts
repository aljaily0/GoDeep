import { describe, expect, it } from "vitest";
import {
  THEME_ATTRIBUTE, THEME_STORAGE_KEY, applyTheme, parsePreference, readPreference, resolveTheme, themeInitScript, toggleTheme, writePreference,
} from "../theme/theme";
import type { PreferenceStorage } from "../theme/theme";

const memory = (initial: Record<string, string> = {}) => {
  const data = new Map(Object.entries(initial));
  return { data, getItem: (k: string) => data.get(k) ?? null, setItem: (k: string, v: string) => { data.set(k, v); }, removeItem: (k: string) => { data.delete(k); } };
};
const broken: PreferenceStorage = { getItem: () => { throw new Error("blocked"); }, setItem: () => { throw new Error("blocked"); }, removeItem: () => { throw new Error("blocked"); } };
const root = () => {
  const attrs = new Map<string, string>();
  return { attrs, setAttribute: (k: string, v: string) => { attrs.set(k, v); }, removeAttribute: (k: string) => { attrs.delete(k); } };
};

describe("theme resolution", () => {
  it("accepts only the two theme names; anything else means system", () => {
    expect(parsePreference("light")).toBe("light");
    expect(parsePreference("dark")).toBe("dark");
    for (const bad of [null, undefined, "", "Light", "system", "<script>"]) expect(parsePreference(bad)).toBe("system");
  });
  it("a stored choice wins over the system; system follows it", () => {
    expect(resolveTheme("dark", true)).toBe("dark");
    expect(resolveTheme("light", false)).toBe("light");
    expect(resolveTheme("system", true)).toBe("light");
    expect(resolveTheme("system", false)).toBe("dark");
  });
  it("toggle flips what is on screen", () => {
    expect(toggleTheme("system", true)).toBe("dark");
    expect(toggleTheme("system", false)).toBe("light");
    expect(toggleTheme("light", false)).toBe("dark");
    expect(toggleTheme("dark", true)).toBe("light");
  });
});

describe("persistence and application", () => {
  it("round-trips a choice and removes the key for system", () => {
    const s = memory();
    writePreference("light", s);
    expect(s.data.get(THEME_STORAGE_KEY)).toBe("light");
    expect(readPreference(s)).toBe("light");
    writePreference("system", s);
    expect(s.data.has(THEME_STORAGE_KEY)).toBe(false);
    expect(readPreference(s)).toBe("system");
  });
  it("survives blocked or missing storage", () => {
    expect(readPreference(broken)).toBe("system");
    expect(readPreference(undefined)).toBe("system");
    expect(() => writePreference("dark", broken)).not.toThrow();
  });
  it("sets the attribute for a forced theme and removes it for system", () => {
    const r = root();
    applyTheme("light", r);
    expect(r.attrs.get(THEME_ATTRIBUTE)).toBe("light");
    applyTheme("system", r);
    expect(r.attrs.has(THEME_ATTRIBUTE)).toBe(false);
  });
});

describe("pre-paint init script", () => {
  const run = (storage: PreferenceStorage) => {
    const r = root();
    new Function("window", "document", themeInitScript)({ localStorage: storage }, { documentElement: r });
    return r.attrs.get(THEME_ATTRIBUTE);
  };
  it("applies only a valid stored theme", () => {
    expect(run(memory({ [THEME_STORAGE_KEY]: "light" }))).toBe("light");
    expect(run(memory({ [THEME_STORAGE_KEY]: "dark" }))).toBe("dark");
    expect(run(memory({ [THEME_STORAGE_KEY]: "purple" }))).toBeUndefined();
    expect(run(memory())).toBeUndefined();
  });
  it("never throws when storage is blocked", () => {
    expect(run(broken)).toBeUndefined();
  });
});
