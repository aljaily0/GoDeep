/** Pure logic of the application shell: breakpoints, sidebar state, mobile drawer, keyboard movement. No React, no DOM. */

/** Widths in px. shell.css uses the same values (a test keeps them in step). */
export const MOBILE_MAX = 720;
export const TABLET_MAX = 1024;
/** From this width the theme and language switches sit in the command bar; below it they live in the account menu. */
export const PREFS_INLINE_MIN = 1200;

export const MOBILE_QUERY = `(max-width: ${MOBILE_MAX}px)`;
export const TABLET_QUERY = `(min-width: ${MOBILE_MAX + 1}px) and (max-width: ${TABLET_MAX}px)`;
export const PREFS_INLINE_QUERY = `(min-width: ${PREFS_INLINE_MIN}px)`;

export const SIDEBAR_STORAGE_KEY = "au_sidebar_collapsed";

/** A saved choice ("1"/"0") wins; otherwise tablet widths start as the icon rail. */
export function initialCollapsed(saved: string | null, tablet: boolean): boolean {
  if (saved === "1" || saved === "0") return saved === "1";
  return tablet;
}

/** The rail is a desktop concept: the mobile drawer always shows full labels. */
export function isRail(collapsed: boolean, mobile: boolean): boolean {
  return collapsed && !mobile;
}

export type DrawerEvent =
  | { type: "open" } | { type: "close" } | { type: "navigate" } | { type: "escape" } | { type: "shortcut" }
  | { type: "viewport"; mobile: boolean };

/** Whether the off-canvas navigation is open after `event`. */
export function drawerReducer(open: boolean, event: DrawerEvent): boolean {
  switch (event.type) {
    case "open": return true;
    case "viewport": return event.mobile ? open : false;
    default: return false;
  }
}

/** Arrow Up/Down (wrapping), Home and End inside the navigation list. null = leave the key to the browser. */
export function navKeyTarget(count: number, index: number, key: string): number | null {
  if (count <= 0 || index < 0) return null;
  switch (key) {
    case "ArrowDown": return (index + 1) % count;
    case "ArrowUp": return (index - 1 + count) % count;
    case "Home": return 0;
    case "End": return count - 1;
    default: return null;
  }
}
