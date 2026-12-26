/**
 * Theme resolution and application (pure: every browser object is passed in, so it is unit tested without a DOM).
 * Model: the stored preference is "light", "dark" or "system" (nothing stored). A forced theme is written as
 * <html data-theme="...">; "system" removes the attribute so tokens.css follows prefers-color-scheme by itself.
 */
export type ThemeName = "dark" | "light";
export type ThemePreference = ThemeName | "system";

export const THEME_STORAGE_KEY = "aurora.theme";
export const THEME_ATTRIBUTE = "data-theme";
export const LIGHT_QUERY = "(prefers-color-scheme: light)";

export type PreferenceStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">;
export type ThemeRoot = Pick<Element, "setAttribute" | "removeAttribute">;

export function parsePreference(raw: unknown): ThemePreference {
  return raw === "light" || raw === "dark" ? raw : "system";
}

/** Mirrors the CSS: dark is the base, light only when forced or (with no forced theme) preferred by the system. */
export function resolveTheme(preference: ThemePreference, systemPrefersLight: boolean): ThemeName {
  if (preference !== "system") return preference;
  return systemPrefersLight ? "light" : "dark";
}

/** The opposite of what is on screen now. */
export function toggleTheme(preference: ThemePreference, systemPrefersLight: boolean): ThemeName {
  return resolveTheme(preference, systemPrefersLight) === "dark" ? "light" : "dark";
}

/** Storage can be missing or throw (private mode, blocked site data): that means "system". */
export function readPreference(storage: PreferenceStorage | undefined): ThemePreference {
  try { return parsePreference(storage?.getItem(THEME_STORAGE_KEY)); } catch { return "system"; }
}

export function writePreference(preference: ThemePreference, storage: PreferenceStorage | undefined): void {
  try {
    if (preference === "system") storage?.removeItem(THEME_STORAGE_KEY);
    else storage?.setItem(THEME_STORAGE_KEY, preference);
  } catch { /* the choice still applies to this page view */ }
}

export function applyTheme(preference: ThemePreference, root: ThemeRoot): void {
  if (preference === "system") root.removeAttribute(THEME_ATTRIBUTE);
  else root.setAttribute(THEME_ATTRIBUTE, preference);
}

/**
 * Runs in <head> before first paint so a forced theme never flashes. Static text built only from the constants above
 * (no user input is interpolated); the stored value is compared against the two allowed names before use.
 */
export const themeInitScript =
  `(function(){try{var p=window.localStorage.getItem(${JSON.stringify(THEME_STORAGE_KEY)});` +
  `if(p==="light"||p==="dark")document.documentElement.setAttribute(${JSON.stringify(THEME_ATTRIBUTE)},p)}catch(e){}})();`;
