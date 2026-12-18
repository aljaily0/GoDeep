/**
 * AURORA "Dark Sovereign + Cyan/Electric Blue" design tokens - typed mirror of tokens/tokens.css.
 * tokens.css is what the browser uses; this file exists so that tests (contrast) and TS code can reference the
 * same values. A unit test asserts that every colour here appears in tokens.css.
 */
export const colors = {
  bg0: "#080F1C", // app canvas
  bg1: "#0D1929", // panels / sidebar / command bar
  bg2: "#142338", // raised cards, inputs
  bg3: "#1B3048", // hover / selected / borders-on-fill
  cyan: "#00D5F2",
  blue: "#168BFF",
  text1: "#F1F7FC",
  text2: "#A8B9CB",
  text3: "#71869D",
  success: "#35D6A0",
  warning: "#FFB84D",
  error: "#FF5C70",
  info: "#168BFF",
  /** Lighter tint of info blue for TEXT (blue #168BFF itself fails AA as text on tinted fills). Derived, not a new brand colour. */
  infoText: "#5DB1FF",
} as const;
export type ColorToken = keyof typeof colors;

/** Text colour placed ON a solid cyan / semantic fill (button, filled badge). Dark canvas colour keeps contrast high. */
export const onAccent = colors.bg0;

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
export const focusRing = { color: colors.cyan, width: "2px", offset: "2px" } as const;
export const breakpoints = { tablet: 1024, mobile: 720 } as const;
