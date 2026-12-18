/** Language-neutral, LTR-safe time helpers (pure). Local time zone of the viewer is used for display and day grouping. */
const p2 = (n: number) => String(n).padStart(2, "0");

/** `YYYY-MM-DD` in local time; the grouping key for day headings. Returns "" for unparsable input. */
export function dayKey(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  return isNaN(d.getTime()) ? "" : `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())}`;
}
/** `HH:mm:ss` local, digits only (never locale digits), so it never reorders inside RTL text. */
export function clockTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  return isNaN(d.getTime()) ? "" : `${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}`;
}
/** `YYYY-MM-DD HH:mm:ss` local; render inside `<bdi dir="ltr">`. */
export function stamp(iso: string | null | undefined): string {
  const k = dayKey(iso);
  return k ? `${k} ${clockTime(iso)}` : "";
}
/** Whole days between the local calendar day of `iso` and of `now` (>= 0 means iso is today or earlier). */
export function daysAgo(iso: string, now: Date): number {
  const d = new Date(iso);
  const a = Date.UTC(d.getFullYear(), d.getMonth(), d.getDate());
  const b = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
  return Math.round((b - a) / 86400000);
}
/** Compact age such as `3d`, `5h`, `12m`, `now`; null when unparsable. Locale-neutral (unit letters are translated by the caller if needed). */
export function ageParts(iso: string, now: Date): { unit: "d" | "h" | "m" | "now"; n: number } | null {
  const t = new Date(iso).getTime();
  if (isNaN(t)) return null;
  const ms = Math.max(0, now.getTime() - t);
  const m = Math.floor(ms / 60000), h = Math.floor(m / 60), d = Math.floor(h / 24);
  if (d >= 1) return { unit: "d", n: d };
  if (h >= 1) return { unit: "h", n: h };
  if (m >= 1) return { unit: "m", n: m };
  return { unit: "now", n: 0 };
}
