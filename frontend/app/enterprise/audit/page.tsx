"use client";
import { useCallback, useState } from "react";
import { orgPath } from "../_lib/api-client";
import { formatDate } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import type { AuditEvent, AuditVerifyResult, Page } from "../_lib/types";
import { Empty, Loading, Notice, PageHeader, PagerFooter, ProblemAlert, RequirePermission, Table } from "../_lib/ui";
import { usePagedList } from "../_lib/use-paged-list";

function AuditView() {
  const { t, lang, client, orgId } = useSession();
  const fetchPage = useCallback((cursor: string | null) =>
    client.get<Page<AuditEvent>>(orgPath(orgId as number, "/audit-events"), { query: { limit: 50, cursor } }), [client, orgId]);
  const list = usePagedList<AuditEvent>(fetchPage, orgId !== null);
  const [verify, setVerify] = useState<AuditVerifyResult | null>(null);
  const [vBusy, setVBusy] = useState(false); const [vErr, setVErr] = useState<Error | null>(null);

  async function runVerify() {
    setVBusy(true); setVErr(null); setVerify(null);
    try { setVerify(await client.get<AuditVerifyResult>(orgPath(orgId as number, "/audit-events/verify"))); }
    catch (e) { setVErr(e as Error); } finally { setVBusy(false); }
  }

  return (
    <>
      <PageHeader title={t("nav_audit")}>
        <div className="row">
          <button type="button" onClick={runVerify} disabled={vBusy}>{vBusy ? t("verifying") : t("verifyChain")}</button>
          <button type="button" className="button-secondary" onClick={list.reload} disabled={list.loading}>{t("refresh")}</button>
        </div>
      </PageHeader>
      <p className="muted">{t("verifyNote")}</p>
      <ProblemAlert error={vErr} />
      {verify && (verify.valid
        ? <Notice>{t("verifyValid", { n: verify.checked })}</Notice>
        : <div className="ent-alert ent-alert-error" role="alert"><strong>{t("verifyInvalid", { seq: verify.first_invalid_seq ?? "?", n: verify.checked })}</strong>
          {verify.reason && <p>{t("verifyReason")}: <code>{verify.reason}</code></p>}</div>)}
      <section className="card" aria-labelledby="audit-list">
        <h2 id="audit-list">{t("nav_audit")}</h2>
        <ProblemAlert error={list.error} onRetry={list.reload} />
        {!list.loaded && list.loading ? <Loading /> : list.loaded && list.items.length === 0 ? <Empty /> : list.items.length > 0 && (
          <Table caption={t("nav_audit")}>
            <thead><tr><th>{t("seq")}</th><th>{t("occurredAt")}</th><th>{t("action")}</th><th>{t("actor")}</th><th>{t("target")}</th><th>{t("details")}</th></tr></thead>
            <tbody>{list.items.map((e) => (
              <tr key={e.id}>
                <td>{e.seq}</td><td>{formatDate(lang, e.occurred_at)}</td><td><code>{e.action}</code></td>
                <td>{e.actor_user_id === null ? "—" : `#${e.actor_user_id}`}</td>
                <td>{e.target_type ?? "—"} {e.target_id && <code>{e.target_id}</code>}</td>
                <td><details><summary>{t("view")}</summary>
                  <pre dir="ltr">{JSON.stringify(e.details, null, 2)}</pre>
                  <p className="ent-mono" dir="ltr">{t("hash")}: {e.event_hash}<br />prev: {e.prev_hash}</p>
                  {e.correlation_id && <p className="ent-meta">{t("correlationId")}: <code>{e.correlation_id}</code></p>}
                </details></td>
              </tr>))}</tbody>
          </Table>)}
        {list.items.length > 0 && <PagerFooter count={list.items.length} next={list.next} loading={list.loading} onMore={list.loadMore} />}
      </section>
    </>
  );
}

export default function AuditPage() {
  return <RequirePermission permission="audit.read"><AuditView /></RequirePermission>;
}
