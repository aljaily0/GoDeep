"use client";
import { useParams } from "next/navigation";
import { UnavailableState } from "../../../_design-system/components/States";
import { Badge } from "../../../_design-system/components/Badge";
import { useSession } from "../../_lib/session";
import { NAV_GROUPS, findItem } from "../../_lib/nav";
import { PageHeader } from "../../_lib/ui";

export default function Unavailable() {
  const { slug } = useParams<{ slug: string }>();
  const { t } = useSession();
  const hit = findItem(NAV_GROUPS, `/enterprise/unavailable/${slug}`);
  const name = hit ? t(hit.item.labelKey) : slug;
  return (
    <>
      <PageHeader title={name}><Badge tone="warning">{t("unavailableBadge")}</Badge></PageHeader>
      {hit && <p className="muted">{t("unavailableGroup")}: {t(hit.group.labelKey)}</p>}
      <UnavailableState title={t("unavailableTitle")}>{t("unavailableBody")} {t("unavailableNoSource")}</UnavailableState>
    </>
  );
}
