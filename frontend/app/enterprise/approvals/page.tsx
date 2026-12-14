"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { newIdempotencyKey, orgPath } from "../_lib/api-client";
import { formatDate } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import type { Approval, ApprovalDecisionIn, ApprovalRequestIn, Page } from "../_lib/types";
import { Empty, Loading, Notice, PageHeader, PagerFooter, ProblemAlert, RequirePermission, StatusBadge, Table } from "../_lib/ui";
import { usePagedList } from "../_lib/use-paged-list";

// Mirrors backend CURRENT_POLICY_VERSION (enterprise_core.py). Editable in the form; backend returns 409 on mismatch.
const DEFAULT_POLICY_VERSION = "iam.v1";
const RESERVED_PREFIX = "agent.result."; // backend RESERVED_OPERATION_PREFIXES: cannot be consumed via /consume

const bindingOf = (a: Approval, reason: string): ApprovalDecisionIn => ({
  operation: a.operation, target_type: a.target_type, target_id: a.target_id,
  artifact_digest: a.artifact_digest, policy_version: a.policy_version, reason,
});

function RequestForm({ onCreated }: { onCreated: () => void }) {
  const { t, client, orgId, can } = useSession();
  const [f, setF] = useState({ operation: "", target_type: "", target_id: "", artifact_digest: "", policy_version: DEFAULT_POLICY_VERSION, ttl: "" });
  const [busy, setBusy] = useState(false); const [err, setErr] = useState<Error | null>(null); const [ok, setOk] = useState("");
  const key = useRef<string | null>(null); const lastSig = useRef("");

  useEffect(() => { // prefill from the agent-execution flow: /enterprise/approvals?operation=...&target_type=...
    const q = new URLSearchParams(window.location.search);
    if (q.get("operation")) setF((p) => ({ ...p, operation: q.get("operation") || "", target_type: q.get("target_type") || "",
      target_id: q.get("target_id") || "", artifact_digest: q.get("artifact_digest") || "", policy_version: q.get("policy_version") || p.policy_version }));
  }, []);

  const set = (k: keyof typeof f) => (e: React.ChangeEvent<HTMLInputElement>) => setF({ ...f, [k]: e.target.value });
  async function submit(e: React.FormEvent) {
    e.preventDefault(); if (busy || orgId === null) return;
    const body: ApprovalRequestIn = { operation: f.operation.trim(), target_type: f.target_type.trim(), target_id: f.target_id.trim(),
      artifact_digest: f.artifact_digest.trim(), policy_version: f.policy_version.trim() };
    if (f.ttl.trim()) body.ttl_seconds = Number(f.ttl);
    const sig = JSON.stringify(body);
    if (!key.current || lastSig.current !== sig) { key.current = newIdempotencyKey(); lastSig.current = sig; }
    setBusy(true); setErr(null); setOk("");
    try {
      await client.post<Approval>(orgPath(orgId, "/approvals"), { body, idempotencyKey: key.current });
      setOk(t("created")); key.current = null; onCreated();
    } catch (e2) { setErr(e2 as Error); } finally { setBusy(false); }
  }
  return (
    <section className="card" aria-labelledby="req-appr">
      <h2 id="req-appr">{t("requestApproval")}</h2>
      <p className="muted">{t("idemNote")}</p>
      <form onSubmit={submit}>
        <div className="ent-grid2">
          <label>{t("operation")}<input value={f.operation} onChange={set("operation")} required pattern="[a-z][a-z0-9_.]{2,119}" dir="ltr" placeholder="agent.result.approve" /></label>
          <label>{t("targetType")}<input value={f.target_type} onChange={set("target_type")} required minLength={2} maxLength={80} dir="ltr" /></label>
          <label>{t("targetId")}<input value={f.target_id} onChange={set("target_id")} required maxLength={80} dir="ltr" /></label>
          <label>{t("policyVersion")}<input value={f.policy_version} onChange={set("policy_version")} required maxLength={40} dir="ltr" /></label>
          <label>{t("ttl")}<input type="number" min={60} max={604800} value={f.ttl} onChange={set("ttl")} dir="ltr" /></label>
        </div>
        <label>{t("artifactDigest")}<input value={f.artifact_digest} onChange={set("artifact_digest")} required pattern="sha256:[0-9a-f]{64}" dir="ltr" /></label>
        <button disabled={busy || !can("tasks.create")}>{busy ? t("creating") : t("create")}</button>
      </form>
      <ProblemAlert error={err} />
      {ok && <Notice>{ok}</Notice>}
    </section>
  );
}

function ApprovalsView() {
  const { t, lang, client, orgId, me, can } = useSession();
  const fetchPage = useCallback((cursor: string | null) =>
    client.get<Page<Approval>>(orgPath(orgId as number, "/approvals"), { query: { limit: 25, cursor } }), [client, orgId]);
  const list = usePagedList<Approval>(fetchPage, orgId !== null);
  const [filter, setFilter] = useState("");
  const [open, setOpen] = useState<string | null>(null); const [reason, setReason] = useState("");
  const [busy, setBusy] = useState<string | null>(null); const [err, setErr] = useState<Error | null>(null); const [ok, setOk] = useState("");
  const shown = filter ? list.items.filter((a) => a.status === filter) : list.items;

  async function act(a: Approval, kind: "grant" | "reject" | "consume") {
    if (kind === "consume" && !window.confirm(t("consumeConfirm"))) return;
    setBusy(a.id); setErr(null); setOk("");
    try {
      const updated = await client.post<Approval>(orgPath(orgId as number, `/approvals/${a.id}/${kind}`), { body: bindingOf(a, kind === "consume" ? "" : reason) });
      list.replace((x) => x.id === a.id, updated);
      setOk(kind === "consume" ? t("consumed") : t("decided")); setOpen(null); setReason("");
    } catch (e) { setErr(e as Error); void list.reload(); } finally { setBusy(null); }
  }

  return (
    <>
      <PageHeader title={t("nav_approvals")}><button type="button" className="button-secondary" onClick={list.reload} disabled={list.loading}>{t("refresh")}</button></PageHeader>
      <Notice kind="info">{t("approvalsNote")}</Notice>
      <RequestForm onCreated={() => void list.reload()} />
      <section className="card" aria-labelledby="appr-list">
        <h2 id="appr-list">{t("nav_approvals")}</h2>
        <label style={{ maxWidth: 260 }}>{t("status")}
          <select value={filter} onChange={(e) => setFilter(e.target.value)}>
            <option value="">{t("allStatuses")}</option>{["pending", "granted", "rejected"].map((s) => <option key={s} value={s}>{t(`st_${s}`)}</option>)}
          </select></label>
        <p className="muted ent-meta">{t("filterClientNote")}</p>
        <ProblemAlert error={list.error} onRetry={list.reload} />
        <ProblemAlert error={err} />
        {ok && <Notice>{ok}</Notice>}
        {!list.loaded && list.loading ? <Loading /> : list.loaded && shown.length === 0 ? <Empty /> : shown.length > 0 && (
          <Table caption={t("nav_approvals")}>
            <thead><tr><th>{t("operation")}</th><th>{t("targetType")} / {t("targetId")}</th><th>{t("status")}</th><th>{t("requestedBy")}</th><th>{t("expiresAt")}</th><th>{t("actions")}</th></tr></thead>
            <tbody>{shown.map((a) => {
              const own = me !== null && a.requested_by === me.id;
              const pending = a.status === "pending";
              const canDecide = can("tasks.approve") && !own;
              const why = own ? t("ownRequest") : !can("tasks.approve") ? t("noApproveRight") : undefined;
              return (
                <tr key={a.id}>
                  <td><code>{a.operation}</code><div className="ent-mono muted">{a.artifact_digest.slice(0, 19)}…</div></td>
                  <td>{a.target_type} / <code>{a.target_id}</code></td>
                  <td><StatusBadge status={a.status} />{a.decision_reason && <div className="muted">{a.decision_reason}</div>}{a.consumed_at && <div className="muted">{t("consumed")}</div>}</td>
                  <td>#{a.requested_by}{own && <> ({t("you")})</>}</td><td>{formatDate(lang, a.expires_at)}</td>
                  <td>
                    {pending && (open === a.id ? (
                      <div>
                        <label>{t("reason")}<input value={reason} maxLength={1000} onChange={(e) => setReason(e.target.value)} /></label>
                        <div className="row">
                          <button type="button" disabled={busy === a.id || !canDecide} onClick={() => act(a, "grant")}>{t("grant")}</button>
                          <button type="button" className="button-danger" disabled={busy === a.id || !canDecide} onClick={() => act(a, "reject")}>{t("reject")}</button>
                          <button type="button" className="button-secondary" onClick={() => setOpen(null)}>{t("cancel")}</button>
                        </div>
                      </div>
                    ) : (
                      <div>
                        <button type="button" disabled={!canDecide} title={why} aria-describedby={why ? `why-${a.id}` : undefined} onClick={() => { setOpen(a.id); setReason(""); }}>{t("grant")} / {t("reject")}</button>
                        {why && <div id={`why-${a.id}`} className="muted ent-meta">{why}</div>}
                      </div>))}
                    {a.status === "granted" && !a.consumed_at && (
                      a.operation.startsWith(RESERVED_PREFIX)
                        ? <span className="muted ent-meta">{t("reservedOp")}</span>
                        : <button type="button" className="button-secondary" disabled={busy === a.id || !can("tasks.update")} onClick={() => act(a, "consume")}>{t("consume")}</button>)}
                  </td>
                </tr>);
            })}</tbody>
          </Table>)}
        {list.items.length > 0 && <PagerFooter count={list.items.length} next={list.next} loading={list.loading} onMore={list.loadMore} />}
      </section>
    </>
  );
}

export default function ApprovalsPage() {
  return <RequirePermission permission="tasks.read"><ApprovalsView /></RequirePermission>;
}
