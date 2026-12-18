/** Pure keyboard logic for Tabs (testable without a DOM). In RTL the visual order is mirrored, so ArrowLeft means "next". */
export type TabKey = "ArrowLeft" | "ArrowRight" | "Home" | "End";

/** Index of the tab that should be activated after `key`, or null when the key is not a tab-navigation key. */
export function nextTabIndex(count: number, current: number, key: string, dir: "rtl" | "ltr"): number | null {
  if (count <= 0) return null;
  const forward = dir === "rtl" ? "ArrowLeft" : "ArrowRight";
  const backward = dir === "rtl" ? "ArrowRight" : "ArrowLeft";
  if (key === forward) return (current + 1) % count;
  if (key === backward) return (current - 1 + count) % count;
  if (key === "Home") return 0;
  if (key === "End") return count - 1;
  return null;
}
