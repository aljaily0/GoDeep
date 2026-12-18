"use client";
import type { ReactNode } from "react";
import { Badge, toneForStatus } from "../../_design-system/components/Badge";
import { Button } from "../../_design-system/components/Button";
import { ageParts } from "./time";
import { useSession } from "./session";
import type { ApprovalState } from "./approvals-logic";

/** Latin identifiers, ids, hashes: isolated and forced LTR so they never reorder inside Arabic text. */
export function Ltr({ children, mono = false }: { children: ReactNode; mono?: boolean }) {
  return <bdi dir="ltr" className={mono ? "au-mono" : "au-bdi-ltr"}>{children}</bdi>;
}

/** `#12` for a user id (the API exposes ids only, no names), isolated for RTL. */
export function UserRef({ id, meId }: { id: number | null; meId?: number | null }) {
  const { t } = useSession();
  if (id === null) return <>{t("ui_noUser")}</>;
  return <><bdi dir="ltr">#{id}</bdi>{meId !== undefined && meId !== null && id === meId && <> ({t("you")})</>}</>;
}

/** Generic status badge for task/execution statuses using the dictionary's st_* labels; falls back to the raw value. */
export function StatusTag({ status }: { status: string }) {
  const { t } = useSession();
  const k = `st_${status}`; const l = t(k);
  return <Badge tone={toneForStatus(status)}>{l === k ? status : l}</Badge>;
}

const APPROVAL_TONE: Record<ApprovalState, "warning" | "success" | "error" | "neutral" | "info"> = {
  pending: "warning", granted: "success", consumed: "info", rejected: "error", expired: "neutral", other: "neutral",
};
export function ApprovalStateTag({ state }: { state: ApprovalState }) {
  const { t } = useSession();
  return <Badge tone={APPROVAL_TONE[state]}>{t(`ap_state_${state}`)}</Badge>;
}

/** Localised compact age ("3 d", "5 h", "12 min", "just now"). */
export function useAgeText() {
  const { t } = useSession();
  return (iso: string, now: Date) => {
    const a = ageParts(iso, now);
    if (!a) return "";
    return a.unit === "d" ? t("ui_ageDays", { n: a.n }) : a.unit === "h" ? t("ui_ageHours", { n: a.n }) : a.unit === "m" ? t("ui_ageMinutes", { n: a.n }) : t("ui_ageNow");
  };
}

/** "Showing n of m loaded" + load-more row shared by the list-like centres. */
export function ListFooter({ shown, total, next, loading, onMore, note }: { shown: number; total: number; next: string | null; loading: boolean; onMore: () => void; note?: string }) {
  const { t } = useSession();
  return (
    <div className="au-loadmore">
      <span role="status">{shown === total ? t("loaded", { n: total }) : t("ui_showing", { n: shown, m: total })}{!next && total > 0 ? ` · ${t("endOfList")}` : ""}{note ? ` · ${note}` : ""}</span>
      {next && <Button size="sm" onClick={onMore} loading={loading}>{loading ? t("loading") : t("loadMore")}</Button>}
    </div>
  );
}
