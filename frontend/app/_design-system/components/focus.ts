/** Focus-trap helpers (pure so they can be tested without a DOM). */
export const FOCUSABLE = 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';

/** Where focus should go on Tab / Shift+Tab inside a trap of `count` focusable elements. Returns null to let the browser decide. */
export function trapTarget(count: number, activeIndex: number, shift: boolean): number | null {
  if (count === 0) return -1; // nothing focusable: keep focus on the container
  if (shift && activeIndex <= 0) return count - 1;
  if (!shift && activeIndex === count - 1) return 0;
  return null;
}
