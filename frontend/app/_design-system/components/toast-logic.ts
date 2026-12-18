/** Pure toast queue (testable without a DOM). */
export type ToastTone = "success" | "error" | "info";
export interface ToastItem { id: number; tone: ToastTone; text: string }
export const MAX_TOASTS = 4;
export const TOAST_MS: Record<ToastTone, number> = { success: 5000, info: 5000, error: 9000 };

/** Appends a toast; when more than MAX_TOASTS are visible the oldest are dropped. */
export function addToast(list: ToastItem[], item: ToastItem): ToastItem[] {
  return [...list, item].slice(-MAX_TOASTS);
}
export function removeToast(list: ToastItem[], id: number): ToastItem[] { return list.filter((t) => t.id !== id); }
