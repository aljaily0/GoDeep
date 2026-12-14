"use client";
import Link from "next/link";
import { useSession } from "./_lib/session";
import { PageHeader } from "./_lib/ui";

export default function Overview() {
  const { t, can, org } = useSession();
  const mods = [
    { href: "tasks", title: "nav_tasks", desc: "moduleTasks", perm: "tasks.read" },
    { href: "approvals", title: "nav_approvals", desc: "moduleApprovals", perm: "tasks.read" },
    { href: "audit", title: "nav_audit", desc: "moduleAudit", perm: "audit.read" },
    { href: "agents", title: "nav_agents", desc: "moduleAgents", perm: "agents.read" },
  ];
  return (
    <>
      <PageHeader title={`${t("nav_overview")}${org ? ` — ${org.name}` : ""}`} />
      <p className="muted">{t("overviewIntro")}</p>
      <ul className="ent-cardlist ent-grid2">
        {mods.map((m) => (
          <li key={m.href} className="card">
            <h2>{can(m.perm) ? <Link href={`/enterprise/${m.href}`}>{t(m.title)}</Link> : t(m.title)}</h2>
            <p>{t(m.desc)}</p>
            <span className={can(m.perm) ? "badge ent-status ent-status-granted" : "ent-unavail"}>
              {can(m.perm) ? t("available") : `${t("noPermission")} (${m.perm})`}
            </span>
          </li>
        ))}
        {["soc", "noc", "evolution", "deployment", "verification"].map((s) => (
          <li key={s} className="card">
            <h2><Link href={`/enterprise/unavailable/${s}`}>{t(`nav_${s}`)}</Link></h2>
            <span className="ent-unavail">{t("unavailableBadge")}</span>
          </li>
        ))}
      </ul>
    </>
  );
}
