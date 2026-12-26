"use client";
import { useEffect, useRef, useState } from "react";
import { SignIn } from "../../_auth/SignIn";
import { Button } from "../../_design-system/components/Button";
import { Icon } from "../../_design-system/components/Icon";
import { ApiProblemError } from "../../enterprise/_lib/api-client";
import { EnterpriseFrame } from "../../enterprise/_shell/EnterpriseFrame";
import { SESSION_COMPANY_KEY, SESSION_ROLE_KEY } from "../../enterprise/_lib/auth-logic";
import { classifyAcceptFailure, parseAccepted, stripFragment, tokenFromHash } from "../../enterprise/_lib/members-logic";
import type { AcceptFailure } from "../../enterprise/_lib/members-logic";
import { useSession } from "../../enterprise/_lib/session";
import { Loading } from "../../enterprise/_lib/ui";

type Result = { kind: "idle" } | { kind: "busy" } | { kind: "ok"; companyId: number; role: string } | { kind: "fail"; failure: AcceptFailure; cid?: string };

function AcceptView({ token }: { token: string | null }) {
  const { t, client, me, phase } = useSession();
  const [res, setRes] = useState<Result>({ kind: "idle" });
  if (phase !== "ready") return <Loading />;
  async function accept() {
    if (!token || res.kind === "busy") return;
    setRes({ kind: "busy" });
    try {
      const parsed = parseAccepted(await client.post<unknown>("/api/invitations/accept", { body: { token } }));
      if (!parsed) { setRes({ kind: "fail", failure: "other" }); return; }
      setRes({ kind: "ok", companyId: parsed.company_id, role: parsed.role });
    } catch (e) {
      const p = e instanceof ApiProblemError ? e : null;
      setRes({ kind: "fail", failure: classifyAcceptFailure(p ? p.status : 0), cid: p?.correlationId });
    }
  }
  function openWorkspace(companyId: number, role: string) {
    try { sessionStorage.setItem(SESSION_COMPANY_KEY, String(companyId)); sessionStorage.setItem(SESSION_ROLE_KEY, role); } catch { /* storage unavailable */ }
    window.location.assign("/enterprise");
  }
  return (
    <section className="au-panel mb-accept au-stack" aria-labelledby="mb-ac-h">
      <h1 id="mb-ac-h">{t("mb_ac_title")}</h1>
      {res.kind === "ok" ? (
        <>
          <div className="au-banner au-banner--success" role="status"><Icon name="check" /><div><strong>{t("mb_ac_okT")}</strong><small>{t("mb_ac_okB", { role: t(`mb_role_${res.role}`) })}</small></div></div>
          <div><Button variant="primary" onClick={() => openWorkspace(res.companyId, res.role)}>{t("mb_ac_open")}</Button></div>
        </>
      ) : !token ? (
        <div className="au-banner au-banner--warning" role="alert"><Icon name="alert" /><div><strong>{t("mb_ac_noTokenT")}</strong><small>{t("mb_ac_noTokenB")}</small></div></div>
      ) : (
        <>
          <p>{t("mb_ac_sub")}</p>
          {me && <p className="au-note">{t("mb_ac_signedAs", { who: me.email })}</p>}
          {res.kind === "fail" && (
            <div className="au-banner au-banner--error" role="alert"><Icon name="alert" /><div><strong>{t(`mb_ac_err_${res.failure}`)}</strong>
              {res.cid && <small>{t("correlationId")}: <bdi dir="ltr"><code>{res.cid}</code></bdi></small>}</div></div>
          )}
          <div><Button variant="primary" loading={res.kind === "busy"} onClick={() => void accept()}>{res.kind === "busy" ? t("mb_ac_busy") : t("mb_ac_accept")}</Button></div>
          <p className="au-note">{t("mb_ac_note")}</p>
        </>
      )}
    </section>
  );
}

/**
 * Invitation acceptance. The token travels in the URL FRAGMENT (`#token=...`, never sent to any server) and is removed from the address
 * bar right after it is read; it then lives only in this component's memory. Without a session the full-screen sign-in is shown here,
 * and after signing in the same page (and the in-memory token) continues. A page reload or an SSO redirect loses the token on purpose:
 * open the original link again.
 */
export default function AcceptInvitationPage() {
  const [token, setToken] = useState<string | null>(null);
  const [read, setRead] = useState(false);
  const [epoch, setEpoch] = useState(0);
  const once = useRef(false); // React strict mode runs effects twice in dev; the fragment can only be read once
  useEffect(() => {
    if (once.current) return; once.current = true;
    setToken(tokenFromHash(window.location.hash));
    window.history.replaceState(null, "", stripFragment(window.location.pathname, window.location.search));
    setRead(true);
  }, []);
  if (!read) return null;
  return (
    <EnterpriseFrame key={epoch} anonFallback={<SignIn allowSuspendedOnly onSignedIn={() => setEpoch((n) => n + 1)} />}>
      <AcceptView token={token} />
    </EnterpriseFrame>
  );
}
