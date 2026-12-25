"use client";
import Link from "next/link";
import type { ReactNode } from "react";
import { Banner } from "../../_design-system/components/Banner";
import { buttonClass } from "../../_design-system/components/Button";
import { Card } from "../../_design-system/components/Card";
import { SkeletonGroup } from "../../_design-system/components/Skeleton";
import { EmptyState, ErrorState } from "../../_design-system/components/States";
import { SectionHeader } from "../../_design-system/components/Header";
import { SOURCE_PERMS, blockState } from "../_lib/command-center";
import type { SourceId } from "../_lib/command-center";
import { useSession } from "../_lib/session";
import type { AsyncState } from "../_lib/use-async";

export type Res<T> = AsyncState<T> & { reload: () => void; updatedAt: Date | null };

export function Section({ id, title, description, href, linkLabel, children }: { id: string; title: string; description?: string; href?: string; linkLabel?: string; children: ReactNode }) {
  return (
    <Card as="section" aria-labelledby={id}>
      <SectionHeader id={id} title={title} description={description}>
        {href && linkLabel && <Link href={href} className={buttonClass("ghost", "sm")}>{linkLabel}</Link>}
      </SectionHeader>
      {children}
    </Card>
  );
}

/** One data source: permission state / skeleton / error with retry / content (with a notice when a refresh failed). */
export function Source<T>({ id, allowed, res, lines = 3, children }: { id: SourceId; allowed: boolean; res: Res<T>; lines?: number; children: (data: T) => ReactNode }) {
  const { t, permStatus } = useSession();
  const state = blockState(permStatus, allowed, res);
  if (state === "permLoading") return <SkeletonGroup label={t("permLoading")} lines={lines} />;
  if (state === "permError") return <EmptyState icon="lock" title={t("permErrorTitle")} />;
  if (state === "forbidden") return <EmptyState icon="lock" title={t("CC_forbidden", { p: SOURCE_PERMS[id] })} />;
  if (state === "loading") return <SkeletonGroup label={t("loading")} lines={lines} />;
  if (state === "error" && res.status === "error") {
    const e = res.error;
    return <ErrorState title={t("CC_loadError")} retryLabel={t("retry")} onRetry={res.reload}
      meta={[e.status ? `${e.status} · ${e.title}` : t("networkError"), e.code ? `${t("errorCode")}: ${e.code}` : "", e.correlationId ? `${t("correlationId")}: ${e.correlationId}` : ""].filter(Boolean)} />;
  }
  return <>
    {res.status === "error" && <Banner tone="warning" live>{t("CC_staleData", { s: t(`CC_src_${id}`) })}</Banner>}
    {children(res.data as T)}
  </>;
}
