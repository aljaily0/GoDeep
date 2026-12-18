/** WCAG 2.x contrast maths (relative luminance, ratio) and the list of colour pairings the design system uses. */
import { colors, onAccent } from "./tokens";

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

/** Composite a translucent colour over an opaque background (used for the tinted badge/alert fills in aurora.css). */
export function blend(fg: string, bg: string, alpha: number): string {
  const f = hexToRgb(fg), b = hexToRgb(bg);
  return "#" + f.map((v, i) => Math.round(v * alpha + b[i] * (1 - alpha)).toString(16).padStart(2, "0")).join("");
}

export interface Pairing { fg: string; bg: string; use: Use; where: string }
const c = colors;
const surfaces = [c.bg0, c.bg1, c.bg2, c.bg3] as const;
const names = ["bg0", "bg1", "bg2", "bg3"] as const;

/** Every pairing the CSS relies on. Anything not listed here must not be used for its stated purpose. */
export const PAIRINGS: Pairing[] = [
  ...surfaces.flatMap((bg, i) => [
    { fg: c.text1, bg, use: "text" as Use, where: `text1 on ${names[i]} (primary text)` },
    { fg: c.text2, bg, use: "text" as Use, where: `text2 on ${names[i]} (secondary text, labels, table headers)` },
    { fg: c.cyan, bg, use: "text" as Use, where: `cyan on ${names[i]} (links, active nav, accents)` },
    { fg: c.blue, bg, use: (i < 3 ? "text" : "ui") as Use, where: `blue on ${names[i]} (${i < 3 ? "info text, links" : "non-text accents only"})` },
    { fg: c.success, bg, use: "text" as Use, where: `success on ${names[i]} (status text)` },
    { fg: c.warning, bg, use: "text" as Use, where: `warning on ${names[i]} (status text)` },
    { fg: c.error, bg, use: (i < 3 ? "text" : "ui") as Use, where: `error on ${names[i]} (${i < 3 ? "status text" : "icons/borders only, not text"})` },
  ]),
  // Muted text: only on the two darkest surfaces (bg0, bg1) and never for essential body copy; meta captions only.
  { fg: c.text3, bg: c.bg0, use: "text", where: "text3 on bg0 (captions, placeholders)" },
  { fg: c.text3, bg: c.bg1, use: "text", where: "text3 on bg1 (captions, placeholders)" },
  { fg: onAccent, bg: c.cyan, use: "text", where: "dark text on cyan fill (primary button)" },
  { fg: onAccent, bg: c.blue, use: "text", where: "dark text on blue fill (info solid badge)" },
  { fg: onAccent, bg: c.success, use: "text", where: "dark text on success fill" },
  { fg: onAccent, bg: c.warning, use: "text", where: "dark text on warning fill" },
  { fg: onAccent, bg: c.error, use: "text", where: "dark text on error fill (danger button)" },
  // Tinted fills (12-14% alpha of the accent over bg1/bg2) used by badges, alerts and state boxes.
  ...([[c.success, .12], [c.warning, .12], [c.error, .12], [c.blue, .14], [c.cyan, .12]] as const).flatMap(([acc, a]) =>
    ([[c.bg1, "bg1"], [c.bg2, "bg2"]] as const).map(([base, bn]) => ({ fg: acc === c.blue ? c.infoText : acc, bg: blend(acc, base, a), use: "text" as Use, where: `${acc} text on its ${Math.round(a * 100)}% tint over ${bn}` }))),
  ...surfaces.map((bg, i) => ({ fg: c.infoText, bg, use: "text" as Use, where: `infoText on ${names[i]}` })),
  { fg: c.cyan, bg: c.bg0, use: "ui", where: "focus ring on bg0" },
  { fg: c.cyan, bg: c.bg3, use: "ui", where: "focus ring on bg3" },
];

/** Pairings that FAIL AA for the stated use and therefore must not be used that way (documented, enforced by test). */
export const FORBIDDEN: Pairing[] = [
  { fg: c.text3, bg: c.bg2, use: "text", where: "text3 on bg2 (do not use)" },
  { fg: c.text3, bg: c.bg3, use: "text", where: "text3 on bg3 (do not use)" },
  { fg: "#FFFFFF", bg: c.blue, use: "text", where: "white text on blue fill (do not use)" },
];

export function evaluate(p: Pairing) {
  const ratio = contrastRatio(p.fg, p.bg);
  return { ...p, ratio, required: THRESHOLD[p.use], pass: ratio >= THRESHOLD[p.use] };
}
