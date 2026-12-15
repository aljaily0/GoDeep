"use client";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { newIdempotencyKey, orgPath } from "../_lib/api-client";
import { formatDate } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import type { AgentExecution, ExecutionCreateIn, Page } from "../_lib/types";
import { Empty, Loading, Notice, PageHeader, PagerFooter, ProblemAlert, RequirePermission, StatusBadge, Table } from "../_lib/ui";
import { usePagedList } from "../_lib/use-paged-list";

// Mirrors backend agent_kernel.APPROVE_OPERATION / APPROVE_TARGET / CURRENT_POLICY_VERSION.
const APPROVE_OPERATION = "agent.result.approve", APPROVE_TARGET = "agent_execution", POLICY = "iam.v1";

function RunForm({ onDone }: { onDone: (e: AgentExecution) => void }) {
  const { t, client, orgId, can } = useSession();
  const [taskId, setTaskId] = useState(""); const [agentId, setAgentId] = useState("");
  const [perms, setPerms] = useState(""); const [payload, setPayload] = useState("{}");
  const [busy, setBusy] = useState(false); const [err, setErr] = useState<Error | null>(null); const [local, setLocal] = useState("");
  const key = useRef<string | null>(null); const lastSig = useRef("");

  async function submit(e: React.FormEvent) {
    e.preventDefault(); if (busy || orgId === null) return;
    setLocal(""); setErr(null);
    const n = Number(taskId);
    if (!Number.isInteger(n) || n < 1) { setLocal(t("invalidNumber")); return; }
    let parsed: unknown;
    try { parsed = JSON.parse(payload || "{}"); } catch { setLocal(t("invalidJson")); return; }
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) { setLocal(t("invalidJson")); return; }
    const body: ExecutionCreateIn = { task_id: n, agent_id: agentId.trim(),
      permissions: perms.split(",").map((s) => s.trim()).filter(Boolean), payload: parsed as Record<string, unknown> };
    const sig = JSON.stringify(body);
    if (!key.current || lastSig.current !== sig) { key.current = newIdempotencyKey(); lastSig.current = sig; }
    setBusy(true);
    try { const r = await client.post<AgentExecution>(orgPath(orgId, "/agent-executions"), { body, idempotencyKey: key.current }); key.current = null; onDone(r); }
    catch (e2) { setErr(e2 as Error); } finally { setBusy(false); }
  }
  return (
    <section className="card" aria-labelledby="run-agent">
      <h2 id="run-agent">{t("runAgent")}</h2>
      <p className="muted">{t("runNote")}</p>
      <form onSubmit={submit}>
        <div className="ent-grid2">
          <label>{t("taskId")}<input inputMode="numeric" value={taskId} onChange={(e) => setTaskId(e.target.value)} required dir="ltr" /></label>
          <label>{t("agentId")}<input value={agentId} onChange={(e) => setAgentId(e.target.value)} required pattern="[a-z][a-z0-9_\-]*" maxLength={100} dir="ltr" aria-describedby="agent-help" />
            <small id="agent-help" className="muted">{t("agentIdHelp")}</small></label>
        </div>
        <label>{t("permissions")}<input value={perms} onChange={(e) => setPerms(e.target.value)} dir="ltr" /></label>
        <label>{t("payload")}<textarea value={payload} onChange={(e) => setPayload(e.target.value)} dir="ltr" spellCheck={false} /></label>
        <button disabled={busy || !can("agents.manage")} title={can("agents.manage") ? undefined : "agents.manage"}>{busy ? t("running") : t("runAgent")}</button>
      </form>
      {busy && <Loading />}
      {local && <div className="ent-alert ent-alert-error" role="alert">{local}</div>}
      <ProblemAlert error={err} />
    </section>
  );
}

function Detail({ id, onChanged, onClose }: { id: number; onChanged: (e: AgentExecution) => void; onClose: () => void }) {
  const { t, lang, client, orgId, can } = useSession();
  const [ex, setEx] = useState<AgentExecution | null>(null); const [err, setErr] = useState<Error | null>(null);
  const [approvalId, setApprovalId] = useState(""); const [busy, setBusy] = useState(false); const [ok, setOk] = useState("");
  useEffect(() => {
    let live = true;
    client.get<AgentExecution>(orgPath(orgId as number, `/agent-executions/${id}`)).then((r) => { if (live) setEx(r); }, (e) => { if (live) setErr(e); });
    return () => { live = false; };
  }, [client, orgId, id]);
  async function approve() {
    setBusy(true); setErr(null); setOk("");
    try {
      const r = await client.post<AgentExecution>(orgPath(orgId as number, `/agent-executions/${id}/approve-result`), { body: { approval_id: approvalId.trim() } });
      setEx(r); onChanged(r); setOk(t("approveResultDone"));
    } catch (e) { setErr(e as Error); } finally { setBusy(false); }
  }
  const approvable = ex && ex.status === "succeeded" && !ex.approved_at && !!ex.result_digest;
  const q = ex?.result_digest ? new URLSearchParams({ operation: APPROVE_OPERATION, target_type: APPROVE_TARGET, target_id: String(ex.id),
    artifact_digest: ex.result_digest, policy_version: POLICY }).toString() : "";
  return (
    <section className="card" aria-labelledby="exec-detail">
      <div className="ent-pagehead"><h2 id="exec-detail">{t("details")} #{id}</h2><button type="button" className="button-secondary" onClick={onClose}>{t("close")}</button></div>
      <ProblemAlert error={err} />
      {!ex && !err && <Loading />}
      {ex && <>
        <dl className="ent-grid2">
          <div><dt className="muted">{t("status")}</dt><dd><StatusBadge status={ex.status} /></dd></div>
          <div><dt className="muted">{t("agentId")}</dt><dd><code>{ex.agent_id}</code> ({t("version")} {ex.agent_version})</dd></div>
          <div><dt className="muted">{t("taskId")}</dt><dd>#{ex.task_id}</dd></div>
          <div><dt className="muted">{t("requestedBy")}</dt><dd><code>{ex.requested_by}</code></dd></div>
          <div><dt className="muted">{t("createdAt")}</dt><dd>{formatDate(lang, ex.created_at)}</dd></div>
          <div><dt className="muted">{t("traceId")}</dt><dd className="ent-mono">{ex.trace_id || "—"}</dd></div>
          <div><dt className="muted">{t("resultDigest")}</dt><dd className="ent-mono" dir="ltr">{ex.result_digest || "—"}</dd></div>
          <div><dt className="muted">{t("approvedAt")}</dt><dd>{formatDate(lang, ex.approved_at)}{ex.approved_by_user_id !== null && ` · ${t("approvedBy")} #${ex.approved_by_user_id}`}</dd></div>
        </dl>
        {ex.error && <div className="ent-alert ent-alert-error"><strong>{t("error")}:</strong> {ex.error}</div>}
        <details><summary>{t("outputRefs")} ({ex.output_refs.length})</summary><pre dir="ltr">{JSON.stringify(ex.output_refs, null, 2)}</pre></details>
        <h3>{t("approveFlow")}</h3>
        <ol className="muted"><li>{t("approveStep1")}</li><li>{t("approveStep2")}</li><li>{t("approveStep3")}</li></ol>
        {approvable ? <>
          <p><Link href={`/enterprise/approvals?${q}`}>{t("prefillRequest")}</Link></p>
          <label>{t("approvalId")}<input value={approvalId} onChange={(e) => setApprovalId(e.target.value)} dir="ltr" maxLength={36} /></label>
          <div className="row"><button type="button" onClick={approve} disabled={busy || !approvalId.trim() || !can("tasks.approve")} title={can("tasks.approve") ? undefined : "tasks.approve"}>{busy ? t("loading") : t("approveResult")}</button></div>
        </> : <p className="muted">{ex.approved_at ? t("approveResultDone") : t("notApprovable")}</p>}
        {ok && <Notice>{ok}</Notice>}
      </>}
    </section>
  );
}

function AgentsView() {
  const { t, lang, client, orgId } = useSession();
  const fetchPage = useCallback((cursor: string | null) =>
    client.get<Page<AgentExecution>>(orgPath(orgId as number, "/agent-executions"), { query: { limit: 25, cursor } }), [client, orgId]);
  const list = usePagedList<AgentExecution>(fetchPage, orgId !== null);
  const [sel, setSel] = useState<number | null>(null);
  return (
    <>
      <PageHeader title={t("nav_agents")}><button type="button" className="button-secondary" onClick={list.reload} disabled={list.loading}>{t("refresh")}</button></PageHeader>
      <RunForm onDone={(e) => { setSel(e.id); void list.reload(); }} />
      {sel !== null && <Detail key={sel} id={sel} onClose={() => setSel(null)} onChanged={(e) => list.replace((x) => x.id === e.id, e)} />}
      <section className="card" aria-labelledby="exec-list">
        <h2 id="exec-list">{t("executions")}</h2>
        <ProblemAlert error={list.error} onRetry={list.reload} />
        {!list.loaded && list.loading ? <Loading /> : list.loaded && list.items.length === 0 ? <Empty /> : list.items.length > 0 && (
          <Table caption={t("executions")}>
            <thead><tr><th>#</th><th>{t("agentId")}</th><th>{t("taskId")}</th><th>{t("status")}</th><th>{t("createdAt")}</th><th>{t("approvedAt")}</th><th>{t("actions")}</th></tr></thead>
            <tbody>{list.items.map((e) => (
              <tr key={e.id}><td>{e.id}</td><td><code>{e.agent_id}</code></td><td>#{e.task_id}</td><td><StatusBadge status={e.status} /></td>
                <td>{formatDate(lang, e.created_at)}</td><td>{formatDate(lang, e.approved_at)}</td>
                <td><button type="button" className="button-secondary" onClick={() => setSel(e.id)}>{t("view")}</button></td></tr>))}</tbody>
          </Table>)}
        {list.items.length > 0 && <PagerFooter count={list.items.length} next={list.next} loading={list.loading} onMore={list.loadMore} />}
      </section>
    </>
  );
}

export default function AgentsPage() {
  return <RequirePermission permission="agents.read"><AgentsView /></RequirePermission>;
}
