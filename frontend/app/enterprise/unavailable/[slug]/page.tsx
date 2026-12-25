"use client";
import Link from "next/link";
import { useParams } from "next/navigation";
import { UnavailableState } from "../../../_design-system/components/States";
import { Badge } from "../../../_design-system/components/Badge";
import { buttonClass } from "../../../_design-system/components/Button";
import { useSession } from "../../_lib/session";
import { NAV_GROUPS, findItem } from "../../_lib/nav";
import { PageHeader } from "../../_lib/ui";
import { SidePanel } from "../../_centers/CenterShell";
import { unavailableInfo } from "../../_centers/figures";

export default function Unavailable() {
  const { slug } = useParams<{ slug: string }>();
  const { t, can } = useSession();
  const hit = findItem(NAV_GROUPS, `/enterprise/unavailable/${slug}`);
  const info = unavailableInfo(slug);
  const name = hit ? t(hit.item.labelKey) : slug;
  const related = (info?.related ?? []).filter((r) => can(r.perm));
  return (
    <>
      <PageHeader title={name}><Badge tone="warning">{t("unavailableBadge")}</Badge></PageHeader>
      {hit && <p className="muted">{t("unavailableGroup")}: {t(hit.group.labelKey)}</p>}
      <UnavailableState title={t("unavailableTitle")}>{t("unavailableBody")} {t("unavailableNoSource")}</UnavailableState>
      {info && (
        <div className="ct-unavail">
          <SidePanel id="ct-un-what" title={t("CT_un_whatTitle")}><p>{t(`CT_un_${info.slug}_what`)}</p></SidePanel>
          <SidePanel id="ct-un-why" title={t("CT_un_whyTitle")}><p>{t(`CT_un_${info.slug}_why`)}</p></SidePanel>
          <SidePanel id="ct-un-today" title={t("CT_un_todayTitle")}>
            <p>{t(`CT_un_${info.slug}_today`)}</p>
            {related.length > 0 && <div className="ct-links">{related.map((r) => <Link key={r.href} href={r.href} className={buttonClass("secondary", "sm")}>{t(r.labelKey)}</Link>)}</div>}
          </SidePanel>
        </div>
      )}
    </>
  );
}
