"use client";
import type { ReactNode } from "react";
import { Badge } from "../../../_design-system/components/Badge";
import { EmptyState, ErrorState, LoadingState, UnavailableState } from "../../../_design-system/components/States";
import type { ApiProblemError } from "../../_lib/api-client";
import { Ltr } from "../../_lib/centre-ui";
import { classifyProblem, stageLabelKey, stageMeta } from "../../_lib/engineering-logic";
import { useSession } from "../../_lib/session";
import { ProblemAlert } from "../../_lib/ui";

export function StageBadge({ stage }: { stage: string }) {
  const { t } = useSession();
  return <Badge tone={stageMeta(stage).tone}>{t(stageLabelKey(stage))}</Badge>;
}

/** Key/value row; `ltr` isolates ids, digests and paths so they never reorder inside Arabic text. */
export function Kv({ label, children }: { label: string; children: ReactNode }) {
  return <><dt>{label}</dt><dd>{children}</dd></>;
}
export function Mono({ children, title }: { children: ReactNode; title?: string }) {
  return <span title={title}><Ltr mono>{children}</Ltr></span>;
}

export interface Res<T> { status: string; data: T | null; error: ApiProblemError | null; reload: () => void }

/**
 * Standard states of a lazily loaded section: loading, unavailable (501/503/disabled, never shown as success), forbidden,
 * "not produced yet" (404 where the resource simply does not exist yet) and error with correlation id and retry.
 */
export function Fetched<T>({ res, emptyText, notFoundIsEmpty = true, children }: { res: Res<T>; emptyText: string; notFoundIsEmpty?: boolean; children: (data: T) => ReactNode }) {
  const { t } = useSession();
  if (res.data === null) {
    if (res.error) {
      const c = classifyProblem(res.error.status, res.error.code, { notFoundIsEmpty });
      if (c === "unavailable") return <UnavailableState title={t("ENG_unavailableTitle")}>{t("ENG_unavailableBody")}</UnavailableState>;
      if (c === "empty") return <EmptyState icon="inbox" title={emptyText} />;
      return <div className="au-stack"><ProblemAlert error={res.error} onRetry={res.reload} /></div>;
    }
    if (res.status === "idle") return <EmptyState icon="inbox" title={emptyText} />;
    return <LoadingState label={t("loading")} />;
  }
  return (
    <div className="au-stack">
      {res.error && <ProblemAlert error={res.error} onRetry={res.reload} />}
      {children(res.data)}
    </div>
  );
}

export { ErrorState };

export function BulletList({ items, empty }: { items: string[]; empty?: string }) {
  if (items.length === 0) return empty ? <p className="eng-muted">{empty}</p> : null;
  return <ul className="eng-list">{items.map((x, i) => <li key={i}>{x}</li>)}</ul>;
}
