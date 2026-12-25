"use client";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { AuthAlert } from "../_auth/SignIn";
import { AuthLayout } from "../_auth/AuthLayout";
import { Button } from "../_design-system/components/Button";
import { Icon } from "../_design-system/components/Icon";
import { Input } from "../_design-system/components/Field";
import { MIN_PASSWORD, classifyAuthFailure, passwordProblemField, resetTokenFromSearch, validateNewPassword } from "../enterprise/_lib/auth-logic";
import type { AuthFailure, PasswordField } from "../enterprise/_lib/auth-logic";
import { SessionProvider, useSession } from "../enterprise/_lib/session";

const API = process.env.NEXT_PUBLIC_API_URL || "http://127.0.0.1:8000";

function ResetForm() {
  const { t } = useSession();
  const [resetToken, setResetToken] = useState("");
  const [password, setPassword] = useState(""); const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState(false); const [done, setDone] = useState(false);
  const [failure, setFailure] = useState<AuthFailure | null>(null);
  const [local, setLocal] = useState("");
  const [invalid, setInvalid] = useState<PasswordField | null>(null);
  const passwordRef = useRef<HTMLInputElement>(null); const confirmRef = useRef<HTMLInputElement>(null);
  useEffect(() => { setResetToken(resetTokenFromSearch(window.location.search)); }, []);

  async function submit(e: FormEvent) {
    e.preventDefault(); if (busy) return;
    setFailure(null); setLocal(""); setInvalid(null);
    const problem = validateNewPassword(password, confirm);
    if (problem) {
      const field = passwordProblemField(problem);
      setInvalid(field); setLocal(t(problem === "mismatch" ? "auth_pwMismatch" : "auth_pwShort", { n: MIN_PASSWORD }));
      (field === "password" ? passwordRef : confirmRef).current?.focus();
      return;
    }
    if (!resetToken) { setLocal(t("auth_noToken")); return; }
    setBusy(true);
    try {
      let r: Response;
      try { r = await fetch(`${API}/api/auth/password-reset/confirm`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token: resetToken, new_password: password }) }); }
      catch { setFailure(classifyAuthFailure(0, null)); return; }
      const d = await r.json().catch(() => ({}));
      if (!r.ok) { setFailure(classifyAuthFailure(r.status, d)); return; }
      setDone(true); setPassword(""); setConfirm("");
    } finally { setBusy(false); }
  }

  const requirements = [
    { id: "length", label: t("GV_auth_req_length", { n: MIN_PASSWORD }), met: password.length >= MIN_PASSWORD },
    { id: "match", label: t("GV_auth_req_match"), met: confirm.length > 0 && confirm === password },
  ];

  return (
    <AuthLayout>
      <form onSubmit={submit} className="sgn-form" aria-labelledby="sgn-title">
        <h1 id="sgn-title">{t("auth_newTitle")}</h1>
        <p className="sgn-sub">{t("auth_newSub")}</p>
        {done && <div className="sgn-ok" role="status"><Icon name="check" size={18} /><p>{t("auth_pwDone")}</p></div>}
        {local && !invalid && <div className="sgn-alert" role="alert"><Icon name="alert" size={18} /><div><strong>{local}</strong></div></div>}
        {failure && <AuthAlert failure={failure} />}
        {!done && <>
          <Input ref={passwordRef} error={invalid === "password" ? local : undefined} label={t("auth_newPassword")} type="password" autoComplete="new-password" dir="ltr" minLength={MIN_PASSWORD} maxLength={256} required value={password} onChange={(e) => setPassword(e.target.value)} hint={t("auth_pwRule", { n: MIN_PASSWORD })} />
          <Input ref={confirmRef} error={invalid === "confirm" ? local : undefined} label={t("auth_confirmPassword")} type="password" autoComplete="new-password" dir="ltr" minLength={MIN_PASSWORD} maxLength={256} required value={confirm} onChange={(e) => setConfirm(e.target.value)} />
          <ul className="sgn-reqs" aria-label={t("GV_auth_pwReqs")}>
            {requirements.map((r) => <li key={r.id} data-met={r.met}><Icon name={r.met ? "check" : "info"} size={14} /><span>{r.label}</span><span className="au-sr-only">: {t(r.met ? "GV_auth_req_met" : "GV_auth_req_unmet")}</span></li>)}
          </ul>
          <Button variant="primary" type="submit" loading={busy} className="sgn-submit">{busy ? t("auth_updating") : t("auth_changePassword")}</Button>
        </>}
        <div className="sgn-links"><Link className="sgn-link" href="/">{t("auth_backToLogin")}</Link></div>
      </form>
    </AuthLayout>
  );
}

export default function ResetPasswordPage() {
  return <SessionProvider><ResetForm /></SessionProvider>;
}
