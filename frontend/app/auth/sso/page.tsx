"use client";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { AuthAlert } from "../../_auth/SignIn";
import { AuthLayout } from "../../_auth/AuthLayout";
import { SkippedMemberships } from "../../_auth/SuspendedNotice";
import {
  SESSION_COMPANY_KEY, SESSION_ROLE_KEY, SESSION_TOKEN_KEY, chooseSignInCompany, classifyAuthFailure, oidcCodeFromHash,
} from "../../enterprise/_lib/auth-logic";
import type { AuthFailure } from "../../enterprise/_lib/auth-logic";
import { SessionProvider, useSession } from "../../enterprise/_lib/session";

const API = process.env.NEXT_PUBLIC_API_URL || "http://127.0.0.1:8000";

/**
 * Completes the SSO login. The backend redirects here with a ONE-TIME code in the URL fragment (`#code=...`); it is removed
 * from the address bar immediately, exchanged via POST for the session token, and the SAME sessionStorage keys as the
 * password login are written before redirecting to the workspace.
 */
function enter(token: string, company: { id: number; role: string }) {
  try { sessionStorage.setItem(SESSION_TOKEN_KEY, token); sessionStorage.setItem(SESSION_COMPANY_KEY, String(company.id)); sessionStorage.setItem(SESSION_ROLE_KEY, company.role); } catch { /* storage unavailable */ }
  window.location.replace("/");
}

function Complete() {
  const { t } = useSession();
  const [failure, setFailure] = useState<AuthFailure | null>(null);
  const [failed, setFailed] = useState(false);
  const [pending, setPending] = useState<{ token: string; id: number; role: string; name: string; skipped: number } | null>(null);
  const started = useRef(false);

  useEffect(() => {
    if (started.current) return; started.current = true;   // the code is single use: never exchange twice (StrictMode)
    const code = oidcCodeFromHash(window.location.hash);
    window.history.replaceState(null, "", window.location.pathname);
    if (!code) { setFailed(true); return; }
    (async () => {
      let r: Response;
      try { r = await fetch(`${API}/api/auth/oidc/exchange`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code }) }); }
      catch { setFailure(classifyAuthFailure(0, null)); return; }
      const d = (await r.json().catch(() => ({}))) as { access_token?: string };
      if (!r.ok || !d.access_token) { setFailed(true); return; }
      const tok = d.access_token;
      let meRes: Response;
      try { meRes = await fetch(`${API}/api/me`, { headers: { Authorization: `Bearer ${tok}` } }); }
      catch { setFailure(classifyAuthFailure(0, null)); return; }
      const me = (await meRes.json().catch(() => ({}))) as { companies?: { id: number; role: string; name?: string; status?: string }[] };
      if (!meRes.ok) { setFailure(classifyAuthFailure(meRes.status, me)); return; }
      const choice = chooseSignInCompany(me.companies);   // a suspended membership is never picked
      if (choice.kind !== "ok") { setFailure({ kind: choice.kind === "suspended" ? "suspended" : "no_company", status: 0 }); return; }
      const c = choice.company;
      if (choice.skipped > 0) { setPending({ token: tok, id: c.id, role: c.role, name: c.name ?? `#${c.id}`, skipped: choice.skipped }); return; }
      enter(tok, c);
    })();
  }, []);

  return (
    <AuthLayout>
      <div className="sgn-form" aria-live="polite">
        <h1 id="sgn-title">{t("auth_sso")}</h1>
        {failure && <AuthAlert failure={failure} />}
        {failed && <p className="sgn-sub" role="alert">{t("auth_ssoFailed")}</p>}
        {!failure && !failed && !pending && <p className="sgn-sub" role="status">{t("auth_ssoCompleting")}</p>}
        {pending && <SkippedMemberships skipped={pending.skipped} company={pending.name} onContinue={() => enter(pending.token, pending)} />}
        {(failure || failed) && <div className="sgn-links"><Link className="sgn-link" href="/">{t("auth_backToLogin")}</Link></div>}
      </div>
    </AuthLayout>
  );
}

export default function SsoCompletePage() {
  return <SessionProvider><Complete /></SessionProvider>;
}
