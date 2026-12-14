"use client";
import Link from "next/link";
import { usePathname } from "next/navigation";
import "./enterprise.css";
import { SessionProvider, useSession } from "./_lib/session";
import { Loading, ProblemAlert } from "./_lib/ui";

const NAV = [
  { slug: "", key: "nav_overview", perm: null },
  { slug: "tasks", key: "nav_tasks", perm: "tasks.read" },
  { slug: "approvals", key: "nav_approvals", perm: "tasks.read" },
  { slug: "audit", key: "nav_audit", perm: "audit.read" },
  { slug: "agents", key: "nav_agents", perm: "agents.read" },
] as const;
export const UNAVAILABLE = ["soc", "noc", "evolution", "deployment", "verification"] as const;

function Shell({ children }: { children: React.ReactNode }) {
  const s = useSession();
  const { t, lang } = s;
  const path = usePathname() || "";
  const dir = lang === "ar" ? "rtl" : "ltr";

  let content: React.ReactNode = children;
  if (s.phase === "loading") content = <Loading />;
  else if (s.phase === "anon") content = (
    <section className="card" aria-labelledby="need-login"><h1 id="need-login">{t("needLoginTitle")}</h1>
      <p>{t("needLoginBody")}</p><Link href="/">{t("goLogin")}</Link></section>);
  else if (s.phase === "error") content = <ProblemAlert error={s.error} />;
  else if (s.orgs.length === 0) content = <div className="ent-alert ent-alert-info" role="status">{t("noOrgs")}</div>;

  const ready = s.phase === "ready" && s.orgs.length > 0;
  const isCurrent = (slug: string) => (slug === "" ? path === "/enterprise" : path.startsWith(`/enterprise/${slug}`));
  return (
    <div className="ent-shell" dir={dir} lang={lang}>
      <a className="ent-skip" href="#ent-main">{t("skip")}</a>
      <div className="ent-top">
        <div><strong>{t("appTitle")}</strong><p className="muted">{t("appSubtitle")}</p></div>
        <div className="ent-top-tools">
          {ready && <>
            <label>{t("orgSwitch")}
              <select value={s.orgId ?? ""} onChange={(e) => s.setOrg(Number(e.target.value))}>
                {s.orgs.map((o) => <option key={o.id} value={o.id}>{o.name}</option>)}
              </select>
            </label>
            <span className="session-role">{t("role")}: {s.role}</span>
          </>}
          <button type="button" className="button-secondary" onClick={() => s.setLang(lang === "ar" ? "en" : "ar")}>{t("language")}</button>
          <Link href="/">{t("backToApp")}</Link>
        </div>
      </div>
      <div className="ent-body">
        <nav className="ent-nav" aria-label={t("navLabel")}>
          <ul>
            {NAV.filter((n) => !ready || !n.perm || s.can(n.perm)).map((n) => (
              <li key={n.slug}><Link href={`/enterprise${n.slug ? "/" + n.slug : ""}`} aria-current={isCurrent(n.slug) ? "page" : undefined}>{t(n.key)}</Link></li>
            ))}
            <li className="ent-sep" aria-hidden="true">{t("unavailableTitle")}</li>
            {UNAVAILABLE.map((slug) => (
              <li key={slug}><Link href={`/enterprise/unavailable/${slug}`} aria-current={isCurrent(`unavailable/${slug}`) ? "page" : undefined}>
                <span>{t(`nav_${slug}`)}</span><span className="ent-unavail">{t("unavailableBadge")}</span></Link></li>
            ))}
          </ul>
        </nav>
        <main id="ent-main" className="ent-main" tabIndex={-1} style={{ padding: 0, margin: 0, width: "auto" }}>{content}</main>
      </div>
    </div>
  );
}

export default function EnterpriseLayout({ children }: { children: React.ReactNode }) {
  return <SessionProvider apiBase={process.env.NEXT_PUBLIC_ENTERPRISE_API_BASE || undefined}><Shell>{children}</Shell></SessionProvider>;
}
