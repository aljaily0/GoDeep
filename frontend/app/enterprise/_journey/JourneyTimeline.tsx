"use client";
import { TimelineItem } from "../../_design-system/components/Timeline";
import { Ltr, UserRef } from "../_lib/centre-ui";
import { formatDate } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import type { JourneyEntry } from "./model";

/** Recorded lifecycle entries, oldest first, exactly as the server (or the record's own fields) reported them. */
export function JourneyTimeline({ entries, label }: { entries: JourneyEntry[]; label: string }) {
  const { t, lang, me } = useSession();
  return (
    <ol className="au-tl jr-tl" aria-label={label}>
      {entries.map((e) => (
        <TimelineItem key={e.id} tone={e.tone}>
          <strong className="jr-entry-title">{t(e.titleKey)}</strong>
          <span className="jr-entry-meta">
            {e.at && <span>{formatDate(lang, e.at)}</span>}
            {e.by !== null ? <span>{t("JR_by")} <UserRef id={e.by} meId={me?.id ?? null} /></span>
              : e.byKind && e.byKind !== "user" ? <span>{t("JR_by")} <Ltr>{e.byKind}</Ltr></span> : null}
          </span>
          {e.reason && <span className="jr-entry-reason">{t("JR_reason")}: <bdi>{e.reason}</bdi></span>}
          {e.facts.length > 0 && <span className="jr-entry-meta">{e.facts.map((f) => <span key={f.labelKey}>{t(f.labelKey)}: <Ltr mono>{f.value}</Ltr></span>)}</span>}
        </TimelineItem>
      ))}
    </ol>
  );
}
