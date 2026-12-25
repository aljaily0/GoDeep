"use client";
import { useEffect } from "react";
import type { ReactNode } from "react";
import { Icon } from "../_design-system/components/Icon";
import type { IconName } from "../_design-system/components/Icon";
import { LanguageToggle } from "../_design-system/components/LanguageToggle";
import { ThemeToggle } from "../_design-system/components/ThemeToggle";
import "../_design-system/styles/aurora.css";
import "./auth.css";
import { dirOf } from "../enterprise/_lib/i18n";
import { useSession } from "../enterprise/_lib/session";

const POINTS: { icon: IconName; title: string; body: string }[] = [
  { icon: "network", title: "auth_pt1_t", body: "auth_pt1_b" },
  { icon: "approvals", title: "auth_pt2_t", body: "auth_pt2_b" },
  { icon: "audit", title: "auth_pt3_t", body: "auth_pt3_b" },
];

/**
 * Full-screen identity frame shared by the sign-in screen and the password-reset page. It sits OUTSIDE the application shell
 * (no sidebar, no session data) and owns the language and theme toggles, the document language/direction and the brand panel.
 */
export function AuthLayout({ children }: { children: ReactNode }) {
  const { t, lang, setLang, langReady } = useSession();
  const dir = dirOf(lang);
  // keep <html lang/dir> in sync (the root layout defaults to ar/rtl), as the application shell does
  useEffect(() => {
    const el = document.documentElement; const prev = [el.lang, el.dir];
    el.lang = lang; el.dir = dir;
    return () => { el.lang = prev[0]; el.dir = prev[1]; };
  }, [lang, dir]);
  return (
    <div className="aurora sgn-root" dir={dir} lang={lang} data-lang-ready={langReady}>
      <aside className="sgn-brand" aria-label={t("brand")}>
        <div className="sgn-brand-inner">
          <div className="sgn-mark" aria-hidden="true"><Icon name="logo" size={26} /></div>
          <p className="sgn-eyebrow">{t("auth_eyebrow")}</p>
          <h2 className="sgn-headline">{t("auth_headline")}</h2>
          <p className="sgn-lead">{t("auth_lead")}</p>
          <ul className="sgn-points">
            {POINTS.map((p) => (
              <li key={p.title}><span className="sgn-point-icon" aria-hidden="true"><Icon name={p.icon} size={18} /></span>
                <span><strong>{t(p.title)}</strong><small>{t(p.body)}</small></span></li>
            ))}
          </ul>
        </div>
        <p className="sgn-foot">{t("auth_foot")}</p>
      </aside>
      <main className="sgn-main" id="sgn-main">
        <div className="sgn-topbar">
          <span className="sgn-topbrand"><span className="au-brand-mark" aria-hidden="true"><Icon name="logo" size={16} /></span>{t("brand")}</span>
          <div className="sgn-prefs">
            <ThemeToggle dir={dir} labels={{ group: t("GV_theme"), system: t("GV_theme_system"), light: t("GV_theme_light"), dark: t("GV_theme_dark") }} />
            <LanguageToggle value={lang} onChange={setLang} label={t("auth_langLabel")} />
          </div>
        </div>
        <div className="sgn-card">{children}</div>
      </main>
    </div>
  );
}
