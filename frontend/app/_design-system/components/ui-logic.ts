/** Pure logic for the newer primitives (tested without a DOM). */
import type { IconName } from "./Icon";
import type { Tone } from "./Badge";

/** Up to two initials; works for Arabic and Latin names (code-point safe). Empty name gives "?". */
export function initials(name: string): string {
  const words = name.trim().split(/\s+/).filter(Boolean);
  if (words.length === 0) return "?";
  const first = (w: string) => Array.from(w.replace(/^\u0627\u0644(?=.)/, ""))[0].toLocaleUpperCase();
  return words.length === 1 ? first(words[0]) : `${first(words[0])}\u200C${first(words[words.length - 1])}`;
}

/** Shape differs per tone so status never depends on colour (the text label is still required). */
export const TONE_ICON: Record<Tone, IconName> = {
  neutral: "minus", accent: "pulse", success: "check", warning: "alert", error: "close", info: "info",
};

/**
 * Radio-group keyboard model: Arrow keys move (horizontal arrows mirrored in RTL) and select, Home/End jump,
 * disabled options are skipped. Returns null when the key is not handled.
 */
export function segmentKeyTarget(disabled: boolean[], index: number, key: string, dir: "rtl" | "ltr"): number | null {
  const enabled = disabled.map((d, i) => (d ? -1 : i)).filter((i) => i >= 0);
  if (enabled.length === 0) return null;
  if (key === "Home") return enabled[0];
  if (key === "End") return enabled[enabled.length - 1];
  const forward = dir === "rtl" ? "ArrowLeft" : "ArrowRight";
  const backward = dir === "rtl" ? "ArrowRight" : "ArrowLeft";
  const step = key === forward || key === "ArrowDown" ? 1 : key === backward || key === "ArrowUp" ? -1 : 0;
  if (step === 0) return null;
  for (let n = 1; n <= disabled.length; n++) {
    const i = (((index + step * n) % disabled.length) + disabled.length) % disabled.length;
    if (!disabled[i]) return i;
  }
  return null;
}

export type StepState = "done" | "current" | "upcoming" | "blocked" | "failed";

/**
 * States for a linear journey. An unknown `currentId` yields all "upcoming": progress is never invented.
 * `currentState` marks the current step as blocked/failed, or "done" when the whole journey reached it.
 */
export function stepStates(ids: string[], currentId: string | null, currentState: Exclude<StepState, "upcoming"> = "current"): StepState[] {
  const at = currentId === null ? -1 : ids.indexOf(currentId);
  return ids.map((_, i) => (at < 0 || i > at ? "upcoming" : i < at ? "done" : currentState));
}
