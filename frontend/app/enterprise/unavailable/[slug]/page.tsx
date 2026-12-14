"use client";
import { useParams } from "next/navigation";
import { useSession } from "../../_lib/session";
import { PageHeader } from "../../_lib/ui";

const KNOWN = ["soc", "noc", "evolution", "deployment", "verification"];

export default function Unavailable() {
  const { slug } = useParams<{ slug: string }>();
  const { t } = useSession();
  const name = KNOWN.includes(slug) ? t(`nav_${slug}`) : slug;
  return (
    <>
      <PageHeader title={name}><span className="ent-unavail">{t("unavailableBadge")}</span></PageHeader>
      <section className="card"><h2>{t("unavailableTitle")}</h2><p>{t("unavailableBody")}</p></section>
    </>
  );
}
