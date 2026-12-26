/** WCAG 2.x contrast maths and the list of colour pairings the design system uses, for every theme. */
import { themes } from "./tokens";
import type { ThemeTokens } from "./tokens";

export function hexToRgb(hex: string): [number, number, number] {
  const m = /^#([0-9a-f]{6})$/i.exec(hex);
  if (!m) throw new Error(`bad hex colour: ${hex}`);
  const n = parseInt(m[1], 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}
export function luminance(hex: string): number {
  const [r, g, b] = hexToRgb(hex).map((v) => { const c = v / 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
export function contrastRatio(a: string, b: string): number {
  const [l1, l2] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (l1 + 0.05) / (l2 + 0.05);
}
/** AA thresholds: normal text 4.5, large text (>=24px, or >=18.66px bold) and UI components/graphics 3. */
export type Use = "text" | "large-text" | "ui";
export const THRESHOLD: Record<Use, number> = { text: 4.5, "large-text": 3, ui: 3 };

/** Composite a translucent colour over an opaque background. */
export function blend(fg: string, bg: string, alpha: number): string {
  const f = hexToRgb(fg), b = hexToRgb(bg);
  return "#" + f.map((v, i) => Math.round(v * alpha + b[i] * (1 - alpha)).toString(16).padStart(2, "0")).join("");
}
/** The opaque colour seen when an `rgba(r,g,b,a)` token is painted over `bg`. */
export function flatten(rgba: string, bg: string): string {
  const m = /^rgba\((\d+),(\d+),(\d+),(\d*\.?\d+)\)$/.exec(rgba);
  if (!m) throw new Error(`bad rgba colour: ${rgba}`);
  return blend("#" + [m[1], m[2], m[3]].map((v) => Number(v).toString(16).padStart(2, "0")).join(""), bg, Number(m[4]));
}

export interface Pairing { fg: string; bg: string; use: Use; where: string }

const SURFACES = ["surface-canvas", "surface-1", "surface-2", "surface-3"] as const;
const TEXT = ["text-primary", "text-secondary", "text-muted", "accent", "success", "warning", "danger", "info-text"] as const;
/** [foreground, tint] - badges, pills, alerts and state boxes. */
const TINTS = [["accent", "accent-bg"], ["success", "success-bg"], ["warning", "warning-bg"], ["danger", "danger-bg"], ["info-text", "info-bg"]] as const;
const FILLS = ["accent", "accent-hover", "accent-active", "accent-alt", "success", "warning", "danger", "danger-hover", "info-text"] as const;
const GRAPHICS = ["accent", "accent-alt", "info", "border-control"] as const;

function pairingsFor(name: string, t: ThemeTokens): Pairing[] {
  const out: Pairing[] = [];
  const add = (fg: string, bg: string, use: Use, where: string) => out.push({ fg, bg, use, where: `${name}: ${where}` });
  for (const s of SURFACES) {
    for (const f of TEXT) add(t[f], t[s], "text", `${f} on ${s}`);
    for (const [fg, tint] of TINTS) {
      const bg = flatten(t[tint], t[s]);
      for (const f of [fg, "text-primary", "text-secondary"] as const) add(t[f], bg, "text", `${f} on ${tint} over ${s}`);
    }
    for (const g of GRAPHICS) add(t[g], t[s], "ui", `${g} graphic/boundary/focus ring on ${s}`);
  }
  for (const f of FILLS) add(t["on-accent"], t[f], "text", `on-accent on ${f} fill`);
  return out;
}

/** Every pairing the CSS relies on, in both themes. Anything not listed here must not be used for its stated purpose. */
export const PAIRINGS: Pairing[] = [...pairingsFor("dark", themes.dark), ...pairingsFor("light", themes.light)];

/** Pairings that FAIL AA for the stated use and therefore must not be used that way (documented, enforced by test). */
export const FORBIDDEN: Pairing[] = [
  { fg: "#FFFFFF", bg: themes.dark["accent-alt"], use: "text", where: "dark: white text on accent-alt fill" },
  { fg: themes.dark["accent-alt"], bg: themes.dark["surface-3"], use: "text", where: "dark: accent-alt as text on surface-3" },
  ...(["dark", "light"] as const).flatMap((n) => (["border", "border-strong"] as const).map((b) => (
    { fg: themes[n][b], bg: themes[n]["surface-1"], use: "ui" as Use, where: `${n}: ${b} as a control boundary` }))),
];

export function evaluate(p: Pairing) {
  const ratio = contrastRatio(p.fg, p.bg);
  return { ...p, ratio, required: THRESHOLD[p.use], pass: ratio >= THRESHOLD[p.use] };
}
