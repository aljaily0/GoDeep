"use client";
import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { Button, buttonClass } from "../_design-system/components/Button";
import { Icon } from "../_design-system/components/Icon";
import { Input } from "../_design-system/components/Field";
import {
  SESSION_COMPANY_KEY, SESSION_ROLE_KEY, SESSION_TOKEN_KEY, chooseSignInCompany, classifyAuthFailure, loginFormBody, parseOidcConfig,
} from "../enterprise/_lib/auth-logic";
import type { AuthFailure } from "../enterprise/_lib/auth-logic";
import { useSession } from "../enterprise/_lib/session";
import { AuthLayout } from "./AuthLayout";
import { SkippedMemberships } from "./SuspendedNotice";

// The classic login talks to the backend directly (not through /backend-proxy), exactly as before.
const API = process.env.NEXT_PUBLIC_API_URL || "http://127.0.0.1:8000";

async function readBody(r: Response): Promise<unknown> { try { return await r.json(); } catch { return {}; } }

export function AuthAlert({ failure }: { failure: AuthFailure }) {
  const { t } = useSession();
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => { ref.current?.focus(); }, [failure]);
  const title = failure.kind === "suspended" ? t("GV_auth_suspendedT") : t(`auth_err_${failure.kind}`);
  const hint = failure.kind === "other" ? undefined : failure.kind === "suspended" ? t("GV_auth_suspendedB") : t(`auth_errHint_${failure.kind}`);
  const detail = failure.kind === "other" || failure.kind === "invalid_request" ? failure.detail ?? (failure.kind === "other" ? failure.title : undefined) : undefined;
  return (
    <div className="sgn-alert" role="alert" id="sgn-alert" ref={ref} tabIndex={-1}>
      <Icon name="alert" size={18} />
      <div>
        <strong>{failure.status ? <bdi dir="ltr">{failure.status}</bdi> : null}{failure.status ? " · " : ""}{title}</strong>
        {hint && <p>{hint}</p>}
        {detail && <p dir="auto">{detail}</p>}
        {failure.correlationId && <small>{t("correlationId")}: <bdi dir="ltr"><code>{failure.correlationId}</code></bdi></small>}
      </div>
    </div>
  );
}

/** Sign-in and password-reset request. On success the classic session keys are written and `onSignedIn` mounts the workspace. */
export function SignIn({ onSignedIn, allowSuspendedOnly = false }: {
  onSignedIn: () => void;
  /** Invitation page only: an account suspended everywhere must still be able to accept an invitation to another company. */
  allowSuspendedOnly?: boolean;
}) {
  const { t } = useSession();
  const [mode, setMode] = useState<"login" | "reset">("login");
  const [email, setEmail] = useState(""); const [password, setPassword] = useState(""); const [mfa, setMfa] = useState("");
  const [showPw, setShowPw] = useState(false); const [showMfa, setShowMfa] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<AuthFailure | null>(null);
  const [notice, setNotice] = useState("");
  const [pending, setPending] = useState<{ token: string; id: number; role: string; name: string; skipped: number } | null>(null);
  const [sso, setSso] = useState<{ enabled: boolean; displayName: string | null }>({ enabled: false, displayName: null });
  // The SSO button is shown only when the backend says OIDC is enabled; any error keeps it hidden.
  useEffect(() => {
    let cancelled = false;
    fetch(`${API}/api/auth/oidc/config`).then((r) => (r.ok ? r.json() : null)).then((d) => { if (!cancelled) setSso(parseOidcConfig(d)); }).catch(() => { /* keep hidden */ });
    return () => { cancelled = true; };
  }, []);

  function switchMode(m: "login" | "reset") { setMode(m); setFailure(null); setNotice(""); }

  function enter(token: string, company: { id: number; role: string }) {
    try { sessionStorage.setItem(SESSION_TOKEN_KEY, token); sessionStorage.setItem(SESSION_COMPANY_KEY, String(company.id)); sessionStorage.setItem(SESSION_ROLE_KEY, company.role); } catch { /* storage unavailable */ }
    onSignedIn();
  }

  async function login(e: FormEvent) {
    e.preventDefault(); if (busy) return;
    setBusy(true); setFailure(null); setNotice("");
    try {
      let r: Response;
      try { r = await fetch(`${API}/api/auth/login`, { method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" }, body: loginFormBody(email, password, mfa) }); }
      catch { setFailure(classifyAuthFailure(0, null)); return; }
      const d = (await readBody(r)) as { access_token?: string };
      if (!r.ok) { setFailure(classifyAuthFailure(r.status, d)); return; }
      const tok = d.access_token as string;
      let meRes: Response;
      try { meRes = await fetch(`${API}/api/me`, { headers: { Authorization: `Bearer ${tok}` } }); }
      catch { setFailure(classifyAuthFailure(0, null)); return; }
      const me = (await readBody(meRes)) as { companies?: { id: number; role: string; name?: string; status?: string }[] };
      if (!meRes.ok) { setFailure(classifyAuthFailure(meRes.status, me)); return; }
      const choice = chooseSignInCompany(me.companies);   // a suspended membership is never picked
      if (choice.kind === "none") { setFailure({ kind: "no_company", status: 0 }); return; }
      if (choice.kind === "suspended") {
        if (allowSuspendedOnly && me.companies) { enter(tok, me.companies[0]); return; }
        setFailure({ kind: "suspended", status: 0 }); return;
      }
      const c = choice.company;
      if (choice.skipped > 0) { setPending({ token: tok, id: c.id, role: c.role, name: c.name ?? `#${c.id}`, skipped: choice.skipped }); return; }
      enter(tok, c);
    } finally { setBusy(false); }
  }

  async function requestReset(e: FormEvent) {
    e.preventDefault(); if (busy) return;
    setBusy(true); setFailure(null); setNotice("");
    try {
      let r: Response;
      try { r = await fetch(`${API}/api/auth/password-reset/request`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ email }) }); }
      catch { setFailure(classifyAuthFailure(0, null)); return; }
      const d = await readBody(r);
      if (!r.ok) { setFailure(classifyAuthFailure(r.status, d)); return; }
      setNotice(t("auth_resetSent"));
    } finally { setBusy(false); }
  }

  return (
    <AuthLayout>
      {pending ? (
        <div className="sgn-form">
          <h1 id="sgn-title">{t("auth_title")}</h1>
          <SkippedMemberships skipped={pending.skipped} company={pending.name} onContinue={() => enter(pending.token, pending)} />
        </div>
      ) : mode === "login" ? (
        <form onSubmit={login} className="sgn-form" aria-labelledby="sgn-title">
          <h1 id="sgn-title">{t("auth_title")}</h1>
          <p className="sgn-sub">{t("auth_sub")}</p>
          {failure && <AuthAlert failure={failure} />}
          <Input label={t("auth_email")} aria-invalid={failure?.kind === "credentials" || undefined} aria-describedby={failure?.kind === "credentials" ? "sgn-alert" : undefined} type="email" name="username" autoComplete="username" dir="ltr" required value={email} onChange={(e) => setEmail(e.target.value)} />
          <div className="au-field">
            <label htmlFor="sgn-pw">{t("auth_password")}</label>
            <div className="sgn-pw">
              <input id="sgn-pw" aria-invalid={failure?.kind === "credentials" || undefined} aria-describedby={failure?.kind === "credentials" ? "sgn-alert" : undefined} className="au-input" name="password" type={showPw ? "text" : "password"} autoComplete="current-password" dir="ltr" required value={password} onChange={(e) => setPassword(e.target.value)} />
              <button type="button" className="sgn-pw-toggle" aria-pressed={showPw} onClick={() => setShowPw((s) => !s)}>{showPw ? t("auth_hide") : t("auth_show")}</button>
            </div>
          </div>
          {showMfa ? (
            <Input label={t("auth_mfa")} hint={t("auth_mfaHint")} name="mfa_code" inputMode="numeric" autoComplete="one-time-code" dir="ltr" maxLength={12} value={mfa} onChange={(e) => setMfa(e.target.value)} />
          ) : (
            <button type="button" className="sgn-link" onClick={() => setShowMfa(true)}>{t("auth_mfaToggle")}</button>
          )}
          <Button variant="primary" type="submit" loading={busy} className="sgn-submit">{busy ? t("auth_signingIn") : t("auth_signIn")}</Button>
          {sso.enabled && (
            <>
              <p className="sgn-note" aria-hidden="true">{t("auth_ssoOr")}</p>
              <a className={buttonClass("secondary", "md", "sgn-submit")} href={`${API}/api/auth/oidc/login`}>{sso.displayName ? `${t("auth_sso")} · ${sso.displayName}` : t("auth_sso")}</a>
            </>
          )}
          <div className="sgn-links"><button type="button" className="sgn-link" onClick={() => switchMode("reset")}>{t("auth_forgot")}</button></div>
          <p className="sgn-note">{t("auth_ownerNote")}</p>
        </form>
      ) : (
        <form onSubmit={requestReset} className="sgn-form" aria-labelledby="sgn-title">
          <h1 id="sgn-title">{t("auth_resetTitle")}</h1>
          <p className="sgn-sub">{t("auth_resetSub")}</p>
          {failure && <AuthAlert failure={failure} />}
          {notice && <div className="sgn-ok" role="status"><Icon name="check" size={18} /><p>{notice}</p></div>}
          <Input label={t("auth_email")} type="email" name="email" autoComplete="email" dir="ltr" required value={email} onChange={(e) => setEmail(e.target.value)} />
          <Button variant="primary" type="submit" loading={busy} className="sgn-submit">{busy ? t("auth_sending") : t("auth_sendReset")}</Button>
          <div className="sgn-links"><button type="button" className="sgn-link" onClick={() => switchMode("login")}>{t("auth_backToLogin")}</button></div>
        </form>
      )}
    </AuthLayout>
  );
}
