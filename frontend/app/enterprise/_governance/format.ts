/** Localised date and time for governance surfaces. Unparsable input is returned as received; absent input is "". */
export function localDateTime(locale: string, iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeStyle: "medium" }).format(d);
}
