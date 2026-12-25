/**
 * AURORA design tokens - typed mirror of the colour and elevation values in tokens/tokens.css.
 * tokens.css is what the browser uses; this file exists so that tests (contrast, sync) and TS code can reference the
 * same values. A unit test asserts that both themes agree, value by value. Keys are the CSS names without `--au-`.
 */
const dark = {
  "surface-canvas": "#080F1C", // app canvas
  "surface-1": "#0D1929", // panels, sidebar, command bar, dialogs
  "surface-2": "#142338", // raised cards, inputs, table headers
  "surface-3": "#1B3048", // hover, selected, tracks
  "text-primary": "#F1F7FC",
  "text-secondary": "#A8B9CB",
  "text-muted": "#8FA3B9",
  border: "#1F3550", // decorative separators only (below 3:1)
  "border-strong": "#2C4768", // decorative emphasis only (below 3:1)
  "border-control": "#66819F", // boundaries of inputs and other controls (>= 3:1)
  accent: "#00D5F2",
  "accent-hover": "#5BE6F8",
  "accent-active": "#00B9D3",
  "accent-alt": "#168BFF", // non-text accents (bars, markers, gradients)
  "on-accent": "#080F1C",
  success: "#35D6A0",
  warning: "#FFB84D",
  danger: "#FF7A89",
  "danger-hover": "#FF95A1",
  info: "#168BFF", // graphics only
  "info-text": "#6FBBFF",
  "accent-bg": "rgba(0,213,242,.12)",
  "success-bg": "rgba(53,214,160,.12)",
  "warning-bg": "rgba(255,184,77,.12)",
  "danger-bg": "rgba(255,122,137,.12)",
  "info-bg": "rgba(22,139,255,.14)",
  "accent-border": "rgba(0,213,242,.4)",
  "success-border": "rgba(53,214,160,.45)",
  "warning-border": "rgba(255,184,77,.45)",
  "danger-border": "rgba(255,122,137,.5)",
  "info-border": "rgba(22,139,255,.5)",
  scrim: "rgba(3,8,16,.72)",
  "shadow-1": "0 1px 2px rgba(0,0,0,.4)",
  "shadow-2": "0 10px 30px -10px rgba(0,0,0,.65)",
  "shadow-pop": "0 18px 48px rgba(0,0,0,.55)",
};

export type ThemeTokens = Record<keyof typeof dark, string>;

const light: ThemeTokens = {
  "surface-canvas": "#F4F7FB",
  "surface-1": "#FFFFFF",
  "surface-2": "#EDF2F8",
  "surface-3": "#E2E9F3",
  "text-primary": "#0E1B2E",
  "text-secondary": "#3D5068",
  "text-muted": "#506178",
  border: "#D7DFEA",
  "border-strong": "#BCC8D8",
  "border-control": "#66778F",
  accent: "#006577",
  "accent-hover": "#005464",
  "accent-active": "#004553",
  "accent-alt": "#0B62D0",
  "on-accent": "#FFFFFF",
  success: "#0A6644",
  warning: "#7F4F00",
  danger: "#AD1F2F",
  "danger-hover": "#8F1826",
  info: "#0B62D0",
  "info-text": "#0A55B0",
  "accent-bg": "rgba(0,101,119,.09)",
  "success-bg": "rgba(10,102,68,.10)",
  "warning-bg": "rgba(127,79,0,.12)",
  "danger-bg": "rgba(173,31,47,.09)",
  "info-bg": "rgba(10,85,176,.09)",
  "accent-border": "rgba(0,101,119,.4)",
  "success-border": "rgba(10,102,68,.45)",
  "warning-border": "rgba(127,79,0,.45)",
  "danger-border": "rgba(173,31,47,.45)",
  "info-border": "rgba(10,85,176,.45)",
  scrim: "rgba(14,27,46,.45)",
  "shadow-1": "0 1px 2px rgba(20,40,70,.08)",
  "shadow-2": "0 10px 30px -12px rgba(20,40,70,.22)",
  "shadow-pop": "0 18px 48px rgba(20,40,70,.22)",
};

export const themes = { dark, light } as const;

export const spacing = { 0: "0", 1: "4px", 2: "8px", 3: "12px", 4: "16px", 5: "20px", 6: "24px", 8: "32px", 10: "40px", 12: "48px", 16: "64px" } as const;
export const radii = { sm: "6px", md: "10px", lg: "14px", xl: "20px", pill: "999px" } as const;
export const typography = {
  fontSans: `"IBM Plex Sans Arabic","Noto Sans Arabic","Segoe UI",Tahoma,Inter,system-ui,sans-serif`,
  fontMono: `ui-monospace,"Cascadia Mono",Consolas,monospace`,
  size: { xs: "0.75rem", sm: "0.8125rem", base: "0.9375rem", md: "1rem", lg: "1.125rem", xl: "1.375rem", "2xl": "1.75rem", "3xl": "2.25rem" },
  weight: { regular: 400, medium: 500, semibold: 600, bold: 700 },
  lineHeight: { tight: 1.25, snug: 1.4, normal: 1.65 },
} as const;
export const zIndex = { base: 0, sticky: 20, sidebar: 40, header: 50, dropdown: 60, overlay: 80, dialog: 90, palette: 95, skip: 100 } as const;
export const motion = { fast: "120ms", base: "200ms", slow: "320ms", easing: "cubic-bezier(.2,.8,.2,1)" } as const;
export const focusRing = { width: "2px", offset: "2px" } as const;
export const breakpoints = { tablet: 1024, mobile: 720 } as const;
