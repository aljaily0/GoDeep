"use client";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Badge } from "../../_design-system/components/Badge";
import { Button } from "../../_design-system/components/Button";
import { ConfirmDialog } from "../../_design-system/components/ConfirmDialog";
import { Drawer } from "../../_design-system/components/Drawer";
import { FilterBar, FilterChips, FilterSearch } from "../../_design-system/components/FilterBar";
import { Input } from "../../_design-system/components/Field";
import { Icon } from "../../_design-system/components/Icon";
import { EmptyState, LoadingState } from "../../_design-system/components/States";
import { TabPanel, Tabs, useTabsId } from "../../_design-system/components/Tabs";
import { useToast } from "../../_design-system/components/Toast";
import { orgPath } from "../_lib/api-client";
import { buildRegistry, checkKillReason, executionsOf, filterExecutions, killChangeBody, killState, verificationOf } from "../_lib/agents-logic";
import { ListFooter, Ltr, StatusTag, UserRef } from "../_lib/centre-ui";
import { dirOf, formatDate, formatNumber } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import { stamp } from "../_lib/time";
import type { AgentExecution, ExecutionArtifact, ExecutionCreateIn, KillSwitchState, Page } from "../_lib/types";
import { ProblemAlert, RequirePermission } from "../_lib/ui";
import { useAsync } from "../_lib/use-async";
import { CenterHeader } from "../_centers/CenterShell";
import { agentState, fleetFigures } from "../_centers/figures";
import { useAutoLoad } from "../_lib/use-autoload";
import { useIdempotencyKey } from "../_lib/use-idem";
import { usePagedList } from "../_lib/use-paged-list";

// Mirrors backend agent_kernel.APPROVE_OPERATION / APPROVE_TARGET / CURRENT_POLICY_VERSION.
const APPROVE_OPERATION = "agent.result.approve", APPROVE_TARGET = "agent_execution", POLICY = "iam.v1";
const PAGE = 100, CAP = 400;

function Row({ label, children }: { label: string; children: React.ReactNode }) { return <><dt>{label}</dt><dd>{children}</dd></>; }

/** Run form state + submit. Lives in the page so the idempotency key survives closing the drawer. */
function useRunForm(onDone: (e: AgentExecution) => void) {
  const { t, client, orgId } = useSession();
  const idem = useIdempotencyKey();
  const [taskId, setTaskId] = useState(""); const [agentId, setAgentId] = useState("");
  const [perms, setPerms] = useState(""); const [payload, setPayload] = useState("{}");
  const [busy, setBusy] = useState(false); const [err, setErr] = useState<Error | null>(null); const [local, setLocal] = useState("");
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
    const key = idem.keyFor(body);
    setBusy(true);
    try { const r = await client.post<AgentExecution>(orgPath(orgId, "/agent-executions"), { body, idempotencyKey: key }); idem.reset(); onDone(r); }
    catch (e2) { setErr(e2 as Error); } finally { setBusy(false); }
  }
  return { taskId, setTaskId, agentId, setAgentId, perms, setPerms, payload, setPayload, busy, err, local, submit };
}

function KillSwitch({ enabled }: { enabled: boolean }) {
  const { t, client, orgId, can, permStatus } = useSession();
  const toast = useToast();
  const [dlg, setDlg] = useState<boolean | null>(null); // the target state being confirmed, or null when closed
  const [reason, setReason] = useState(""); const [touched, setTouched] = useState(false); const [busy, setBusy] = useState(false); const [putErr, setPutErr] = useState<Error | null>(null);
  const fn = useCallback(() => client.get<KillSwitchState>(orgPath(orgId as number, "/agent-kill-switch")), [client, orgId]);
  const ks = useAsync(fn, enabled && orgId !== null);
  const st = killState(ks.data);
  const canManage = can("agents.manage");
  const rc = checkKillReason(reason);
  function open(target: boolean) { setReason(""); setTouched(false); setPutErr(null); setDlg(target); }
  async function change() {
    if (dlg === null || busy || orgId === null) return;
    if (rc !== "ok") { setTouched(true); return; }
    setBusy(true); setPutErr(null);
    try {
      const r = await client.put<{ active: boolean; changed: boolean }>(orgPath(orgId, "/agent-kill-switch"), { body: killChangeBody(dlg, reason) });
      toast.push(r.changed ? "success" : "info", r.changed ? t(dlg ? "ag_ksOnDone" : "ag_ksOffDone") : t("ag_ksNoChange"));
      setDlg(null); await ks.reload();
    } catch (e) { setPutErr(e as Error); toast.push("error", (e as Error).message || t("error")); } finally { setBusy(false); }
  }
  const unknownLoading = !ks.data && ks.status !== "error";
  if (unknownLoading) return <div className="ag-kill is-unknown" role="status"><div className="ag-kill-icon"><span className="au-spinner" aria-hidden="true" /></div><div><h2>{t("loading")}</h2></div></div>;
  const cls = st === "active" ? "is-on" : st === "inactive" ? "is-off" : "is-unknown";
  const title = st === "active" ? t("ag_ksOnTitle") : st === "inactive" ? t("ag_ksOffTitle") : t("ag_ksUnknownTitle");
  const body = st === "active" ? t("ag_ksOnBody") : st === "inactive" ? t("ag_ksOffBody") : t("ag_ksUnknownBody");
  const gv = ks.data ? (ks.data.global_active === null ? t("ui_unknown") : ks.data.global_active ? t("ag_on") : t("ag_off")) : null;
  return (
    <section className={`ag-kill ${cls}`} aria-labelledby="ag-ks-h" role={st === "active" ? "alert" : undefined}>
      <div className="ag-kill-icon"><Icon name={st === "active" ? "alert" : st === "inactive" ? "shield" : "info"} size={24} /></div>
      <div>
        <h2 id="ag-ks-h">{title}</h2>
        <p>{body}</p>
        {ks.data && <div className="ag-kill-meta"><span>{t("ag_ksGlobal", { v: gv ?? "" })}</span><span>{t("ag_ksStorage", { v: ks.data.persistence })}</span></div>}
        <p className="au-note" style={{ marginTop: 6 }}>{t("ag_ksNote")}</p>
        {ks.data && (canManage
          ? <div style={{ marginTop: 10 }}><Button variant={st === "active" ? "secondary" : "danger"} icon={<Icon name={st === "active" ? "shield" : "alert"} size={14} />} onClick={() => open(st !== "active")}>{st === "active" ? t("ag_ksDeactivate") : t("ag_ksActivate")}</Button></div>
          : permStatus === "ready" && <p className="au-note"><Icon name="lock" size={14} /> {t("ag_ksNoManage")}</p>)}
        {ks.status === "error" && <ProblemAlert error={ks.error} onRetry={() => void ks.reload()} />}
      </div>
      <Badge tone={st === "active" ? "error" : st === "inactive" ? "success" : "warning"}>{st === "active" ? t("ag_on") : st === "inactive" ? t("ag_off") : t("ui_unknown")}</Badge>
      <ConfirmDialog open={dlg !== null} busy={busy} tone={dlg ? "danger" : "primary"} cancelLabel={t("cancel")}
        title={dlg ? t("ag_ksConfirmOnTitle") : t("ag_ksConfirmOffTitle")} confirmLabel={dlg ? t("ag_ksConfirmOnBtn") : t("ag_ksConfirmOffBtn")}
        onCancel={() => { if (!busy) setDlg(null); }} onConfirm={() => void change()}>
        <div className="au-stack">
          {dlg && <div className="au-banner au-banner--error" role="alert"><Icon name="alert" /><div><strong>{t("ag_ksConfirmOnBody")}</strong></div></div>}
          {dlg === false && <p>{t("ag_ksConfirmOffBody")}</p>}
          <div className="au-field"><label htmlFor="ag-ks-reason">{t("ag_ksReasonLabel")}</label>
            <textarea id="ag-ks-reason" className="au-textarea" rows={3} maxLength={600} value={reason} onChange={(e) => setReason(e.target.value)} aria-describedby="ag-ks-reason-h" aria-invalid={(reason !== "" || touched) && rc !== "ok"} />
            <small id="ag-ks-reason-h" className="muted">{(reason !== "" || touched) && rc === "short" ? t("ag_ksReasonShort") : rc === "long" ? t("ag_ksReasonLong") : t("ag_ksReasonHint")}</small></div>
          <ProblemAlert error={putErr} />
        </div>
      </ConfirmDialog>
    </section>
  );
}

function ExecutionDrawer({ id, back, onBack, onClose, onChanged }: { id: number; back: string | null; onBack: () => void; onClose: () => void; onChanged: (e: AgentExecution) => void }) {
  const { t, lang, client, orgId, can } = useSession();
  const toast = useToast();
  const tabsId = useTabsId();
  const [tab, setTab] = useState("overview");
  const [ex, setEx] = useState<AgentExecution | null>(null); const [err, setErr] = useState<Error | null>(null);
  const [approvalId, setApprovalId] = useState(""); const [busy, setBusy] = useState(false);
  const [arts, setArts] = useState<ExecutionArtifact[] | null>(null); const [artErr, setArtErr] = useState<Error | null>(null);
  useEffect(() => {
    let live = true;
    setArts(null); setArtErr(null);
    client.get<{ items: ExecutionArtifact[] }>(orgPath(orgId as number, `/agent-executions/${id}/artifacts`)).then((r) => { if (live) setArts(r.items); }, (e) => { if (live) setArtErr(e); });
    return () => { live = false; };
  }, [client, orgId, id]);
  useEffect(() => {
    let live = true;
    setEx(null); setErr(null);
    client.get<AgentExecution>(orgPath(orgId as number, `/agent-executions/${id}`)).then((r) => { if (live) setEx(r); }, (e) => { if (live) setErr(e); });
    return () => { live = false; };
  }, [client, orgId, id]);
  async function approve() {
    setBusy(true); setErr(null);
    try {
      const r = await client.post<AgentExecution>(orgPath(orgId as number, `/agent-executions/${id}/approve-result`), { body: { approval_id: approvalId.trim() } });
      setEx(r); onChanged(r); toast.push("success", t("approveResultDone"));
    } catch (e) { setErr(e as Error); } finally { setBusy(false); }
  }
  const approvable = !!ex && ex.status === "succeeded" && !ex.approved_at && !!ex.result_digest;
  const q = ex?.result_digest ? new URLSearchParams({ operation: APPROVE_OPERATION, target_type: APPROVE_TARGET, target_id: String(ex.id),
    artifact_digest: ex.result_digest, policy_version: POLICY }).toString() : "";
  const v = ex ? verificationOf(ex) : null;
  return (
    <Drawer open onClose={onClose} size="lg" title={t("ag_execTitle", { id })} closeLabel={t("ui_closePanel")}
      subtitle={ex ? <><StatusTag status={ex.status} /><Ltr mono>{ex.agent_id}</Ltr>{back && <Button size="sm" variant="ghost" onClick={onBack}>{t("ag_backToAgent")}</Button>}</> : back ? <Button size="sm" variant="ghost" onClick={onBack}>{t("ag_backToAgent")}</Button> : undefined}>
      {!ex && !err && <LoadingState label={t("loading")} />}
      <ProblemAlert error={err} />
      {ex && <>
        {ex.error && <div className="au-banner au-banner--error" role="alert"><Icon name="alert" /><div><strong>{t("error")}</strong><small style={{ color: "var(--au-text-1)" }}>{ex.error}</small></div></div>}
        <Tabs idBase={tabsId} dir={dirOf(lang)} label={t("ui_tabsLabel")} value={tab} onChange={setTab}
          tabs={[{ id: "overview", label: t("ag_tabOverview") }, { id: "result", label: t("ag_tabResult") }, { id: "output", label: t("ag_tabOutput"), count: arts ? arts.length : ex.output_refs.length }]} />
        <TabPanel idBase={tabsId} id="overview" active={tab === "overview"}>
          <dl className="au-kv">
            <Row label={t("status")}><StatusTag status={ex.status} /></Row>
            <Row label={t("agentId")}><Ltr mono>{ex.agent_id}</Ltr> ({t("version")} <Ltr mono>{ex.agent_version}</Ltr>)</Row>
            <Row label={t("taskId")}><bdi dir="ltr">#{ex.task_id}</bdi></Row>
            <Row label={t("requestedBy")}><Ltr mono>{ex.requested_by}</Ltr></Row>
            <Row label={t("createdAt")}><Ltr mono>{stamp(ex.created_at)}</Ltr></Row>
            <Row label={t("ag_completedAt")}>{ex.completed_at ? <Ltr mono>{stamp(ex.completed_at)}</Ltr> : "—"}</Row>
            <Row label={t("traceId")}>{ex.trace_id ? <Ltr mono>{ex.trace_id}</Ltr> : "—"}</Row>
          </dl>
        </TabPanel>
        <TabPanel idBase={tabsId} id="result" active={tab === "result"}>
          <section className="au-block" aria-labelledby="ag-ver">
            <h3 id="ag-ver">{t("ag_verification")}</h3>
            <ul className="au-stack" style={{ listStyle: "none", margin: 0, padding: 0 }}>
              <li><Icon name={v!.hasDigest ? "check" : "info"} size={14} /> {v!.hasDigest ? t("ag_digestYes") : t("ag_digestNo")}</li>
              <li><Icon name={v!.approved ? "check" : "clock"} size={14} /> {v!.approved ? t("ag_approvedYes") : t("ag_approvedNo")}</li>
            </ul>
            <dl className="au-kv" style={{ marginTop: 10 }}>
              <Row label={t("resultDigest")}>{ex.result_digest ? <Ltr mono>{ex.result_digest}</Ltr> : "—"}</Row>
              <Row label={t("approvedAt")}>{ex.approved_at ? <><Ltr mono>{stamp(ex.approved_at)}</Ltr>{ex.approved_by_user_id !== null && <> · {t("approvedBy")} <UserRef id={ex.approved_by_user_id} /></>}</> : "—"}</Row>
              <Row label={t("ag_approvalIdLinked")}>{v!.approvalId ? <Ltr mono>{v!.approvalId}</Ltr> : "—"}</Row>
            </dl>
          </section>
          <section className="au-block" aria-labelledby="ag-flow">
            <h3 id="ag-flow">{t("approveFlow")}</h3>
            <ol className="muted" style={{ margin: "0 0 10px", paddingInlineStart: 20 }}><li>{t("approveStep1")}</li><li>{t("approveStep2")}</li><li>{t("approveStep3")}</li></ol>
            {approvable ? <div className="au-stack">
              <p style={{ margin: 0 }}><Link href={`/enterprise/approvals?${q}`}>{t("prefillRequest")}</Link></p>
              <Input label={t("approvalId")} value={approvalId} onChange={(e) => setApprovalId(e.target.value)} dir="ltr" maxLength={36} />
              <div className="au-inline"><Button variant="primary" onClick={() => void approve()} loading={busy} disabled={busy || !approvalId.trim() || !can("tasks.approve")} title={can("tasks.approve") ? undefined : "tasks.approve"}>{busy ? t("loading") : t("approveResult")}</Button></div>
            </div> : <p className="au-note">{ex.approved_at ? t("approveResultDone") : t("notApprovable")}</p>}
          </section>
        </TabPanel>
        <TabPanel idBase={tabsId} id="output" active={tab === "output"}>
          <ProblemAlert error={artErr} />
          {!arts && !artErr && <LoadingState label={t("loading")} />}
          {arts && arts.length === 0 && (ex.output_refs.length === 0 ? <p className="au-note">{t("empty")}</p> : <pre className="au-pre" dir="ltr">{JSON.stringify(ex.output_refs, null, 2)}</pre>)}
          {arts && arts.map((a) => (
            <section className="au-block" key={a.id} aria-label={a.kind}>
              <dl className="au-kv">
                <Row label={t("agentId")}><Ltr mono>{a.producer}</Ltr> <Badge>{a.classification}</Badge></Row>
                <Row label={t("resultDigest")}><Ltr mono>sha256:{a.sha256}</Ltr></Row>
              </dl>
              {a.content_withheld ? <p className="au-note">{t("ag_outputWithheld")}</p> : <pre className="au-pre" dir="ltr">{a.json !== null && a.json !== undefined ? JSON.stringify(a.json, null, 2) : a.content}</pre>}
            </section>))}
          <p className="au-note">{t("ui_copyNote")}</p>
        </TabPanel>
      </>}
    </Drawer>
  );
}

type Sel = { kind: "agent"; id: string } | { kind: "exec"; id: number; from: string | null } | null;

function AgentsView() {
  const { t, lang, client, orgId, can } = useSession();
  const toast = useToast();
  const tabsId = useTabsId();
  const fetchPage = useCallback((cursor: string | null) =>
    client.get<Page<AgentExecution>>(orgPath(orgId as number, "/agent-executions"), { query: { limit: PAGE, cursor } }), [client, orgId]);
  const list = usePagedList<AgentExecution>(fetchPage, orgId !== null);
  useAutoLoad(list, CAP);

  const [tab, setTab] = useState("registry");
  const [sel, setSel] = useState<Sel>(null);
  const [runOpen, setRunOpen] = useState(false);
  const [status, setStatus] = useState(""); const [query, setQuery] = useState("");
  const [agentTab, setAgentTab] = useState("history");
  const run = useRunForm((e) => { setRunOpen(false); setSel({ kind: "exec", id: e.id, from: null }); void list.reload(); toast.push("success", t("created")); });

  // deep link from Approvals: /enterprise/agents?execution=<id> opens that execution (additive; the route is unchanged)
  useEffect(() => { const q = Number(new URLSearchParams(window.location.search).get("execution")); if (Number.isInteger(q) && q > 0) { setSel({ kind: "exec", id: q, from: null }); setTab("executions"); } }, []);

  const registry = useMemo(() => buildRegistry(list.items), [list.items]);
  const shown = useMemo(() => filterExecutions(list.items, status, query), [list.items, status, query]);
  const statusCounts = useMemo(() => { const c: Record<string, number> = {}; for (const e of list.items) c[e.status] = (c[e.status] ?? 0) + 1; return c; }, [list.items]);
  const fleet = useMemo(() => fleetFigures(registry), [registry]);
  const num = (n: number) => formatNumber(lang, n);
  const agentRow = sel?.kind === "agent" ? registry.find((r) => r.agentId === sel.id) ?? null : null;

  const execTable = (items: AgentExecution[], from: string | null) => (
    <div className="au-table-wrap" role="region" aria-label={t("executions")} tabIndex={0}>
      <table className="au-table au-table--stack">
        <caption className="au-sr-only">{t("executions")}</caption>
        <thead><tr><th scope="col">#</th><th scope="col">{t("agentId")}</th><th scope="col">{t("taskId")}</th><th scope="col">{t("status")}</th><th scope="col">{t("createdAt")}</th><th scope="col">{t("approvedAt")}</th><th scope="col">{t("actions")}</th></tr></thead>
        <tbody>{items.map((e) => (
          <tr key={e.id}>
            <td><span className="au-cell-label">#</span><bdi dir="ltr">{e.id}</bdi></td>
            <td><span className="au-cell-label">{t("agentId")}</span><Ltr mono>{e.agent_id}</Ltr></td>
            <td><span className="au-cell-label">{t("taskId")}</span><bdi dir="ltr">#{e.task_id}</bdi></td>
            <td><span className="au-cell-label">{t("status")}</span><StatusTag status={e.status} /></td>
            <td><span className="au-cell-label">{t("createdAt")}</span>{formatDate(lang, e.created_at)}</td>
            <td><span className="au-cell-label">{t("approvedAt")}</span>{formatDate(lang, e.approved_at)}</td>
            <td><span className="au-cell-label">{t("actions")}</span><Button size="sm" onClick={() => setSel({ kind: "exec", id: e.id, from })}>{t("view")}</Button></td>
          </tr>))}</tbody>
      </table>
    </div>
  );

  return (
    <>
      <CenterHeader title={t("nav_agents")} purpose={t("ag_subtitle")} figuresLabel={t("CT_figures")}
        note={list.next ? t("CT_ag_partial", { n: num(list.items.length) }) : undefined}
        figures={list.loaded ? [
          { id: "agents", label: t("CT_ag_agents"), value: num(fleet.agents) },
          { id: "runs", label: t("ag_colRuns"), value: num(fleet.runs) },
          { id: "running", label: t("st_running"), value: num(fleet.running), tone: fleet.running > 0 ? "warning" : undefined },
          { id: "attention", label: t("CT_ag_attention"), value: num(fleet.attention), tone: fleet.attention > 0 ? "error" : undefined },
          { id: "awaiting", label: t("ag_colAwaiting"), value: num(fleet.awaiting), tone: fleet.awaiting > 0 ? "info" : undefined },
        ] : undefined}>
        <Button onClick={() => void list.reload()} loading={list.loading && list.loaded} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
        <Button variant="primary" icon={<Icon name="plus" size={16} />} onClick={() => setRunOpen(true)}>{t("runAgent")}</Button>
      </CenterHeader>

      <KillSwitch enabled />

      <Tabs idBase={tabsId} dir={dirOf(lang)} label={t("ui_tabsLabel")} value={tab} onChange={setTab}
        tabs={[{ id: "registry", label: t("ag_tabRegistry"), count: registry.length }, { id: "executions", label: t("ag_tabExec"), count: list.items.length }]} />
      <ProblemAlert error={list.error} onRetry={() => void list.reload()} />

      <TabPanel idBase={tabsId} id="registry" active={tab === "registry"}>
        <div className="au-banner au-banner--info"><Icon name="info" /><div><small style={{ color: "var(--au-text-1)" }}>{t("ag_regNote")}</small></div></div>
        {!list.loaded && list.loading ? <LoadingState label={t("loading")} />
          : registry.length === 0 ? <EmptyState icon="agents" title={t("ag_emptyReg")} />
          : <ul className="ct-fleet" aria-label={t("ag_tabRegistry")}>{registry.map((r) => {
            const state = agentState(r);
            return (
              <li key={r.agentId} className={`ct-agent ct-agent--${state}`}>
                <div className="ct-agent-head">
                  <button type="button" className="au-linkbtn" aria-haspopup="dialog" onClick={() => { setSel({ kind: "agent", id: r.agentId }); setAgentTab("history"); }}><Ltr mono>{r.agentId}</Ltr></button>
                  <Badge tone={state === "attention" ? "error" : state === "running" ? "warning" : state === "awaiting" ? "info" : "neutral"}>{t(`CT_ag_state_${state}`)}</Badge>
                </div>
                <span className="au-note">{t("ag_colVersion")}: <Ltr mono>{r.latestVersion}</Ltr> · {t("ag_colRuns")}: {num(r.runs)}</span>
                <span className="ag-bar" aria-hidden="true">{(["succeeded", "running", "failed", "blocked"] as const).map((s) => r[s] > 0 && <span key={s} className={`s-${s}`} style={{ width: `${(r[s] / r.runs) * 100}%` }} />)}</span>
                <span>{t("st_succeeded")} {num(r.succeeded)}{r.failed > 0 && <> · {t("st_failed")} {num(r.failed)}</>}{r.blocked > 0 && <> · {t("st_blocked")} {num(r.blocked)}</>}{r.running > 0 && <> · {t("st_running")} {num(r.running)}</>}</span>
                <span>{t("ag_colLast")}: {formatDate(lang, r.lastRunAt)}{r.lastStatus && <> <StatusTag status={r.lastStatus} /></>}</span>
                {r.awaitingApproval > 0 && <span><Badge tone="warning">{t("ag_colAwaiting")}: {num(r.awaitingApproval)}</Badge></span>}
              </li>
            );
          })}</ul>}
        {list.items.length > 0 && <ListFooter shown={list.items.length} total={list.items.length} next={list.next} loading={list.loading} onMore={list.loadMore} />}
      </TabPanel>

      <TabPanel idBase={tabsId} id="executions" active={tab === "executions"}>
        <FilterBar label={t("ui_filters")} summary={list.loaded ? t("ui_showing", { n: shown.length, m: list.items.length }) : undefined}
          actions={status || query ? <Button size="sm" variant="ghost" onClick={() => { setStatus(""); setQuery(""); }}>{t("ui_clear")}</Button> : undefined}>
          <div className="au-filter"><FilterChips label={t("status")} value={status} onChange={setStatus} allLabel={{ value: "", label: t("allStatuses"), count: list.items.length }}
            options={["running", "succeeded", "failed", "blocked"].map((s) => ({ value: s, label: t(`st_${s}`), count: statusCounts[s] ?? 0 }))} /></div>
          <FilterSearch label={t("ag_search")} value={query} onChange={setQuery} placeholder={t("ui_searchPh")} />
        </FilterBar>
        {!list.loaded && list.loading ? <LoadingState label={t("loading")} />
          : list.loaded && list.items.length === 0 ? <EmptyState icon="agents" title={t("ag_emptyExec")} />
          : shown.length === 0 ? <EmptyState icon="filter" title={t("ag_emptyFiltered")} />
          : execTable(shown, null)}
        {list.items.length > 0 && <ListFooter shown={shown.length} total={list.items.length} next={list.next} loading={list.loading} onMore={list.loadMore} />}
      </TabPanel>

      {sel?.kind === "agent" && (
        <Drawer open onClose={() => setSel(null)} size="lg" title={t("ag_agentTitle", { id: sel.id })} closeLabel={t("ui_closePanel")}
          subtitle={agentRow ? <><span>{t("version")} <Ltr mono>{agentRow.latestVersion}</Ltr></span>{agentRow.lastStatus && <StatusTag status={agentRow.lastStatus} />}</> : undefined}>
          <Tabs idBase={`${tabsId}a`} dir={dirOf(lang)} label={t("ui_tabsLabel")} value={agentTab} onChange={setAgentTab}
            tabs={[{ id: "history", label: t("ag_tabHistory"), count: executionsOf(list.items, sel.id).length }, { id: "about", label: t("ag_tabAbout") }]} />
          <TabPanel idBase={`${tabsId}a`} id="history" active={agentTab === "history"}>
            <p className="au-note">{t("ag_executionsOf")}</p>
            {executionsOf(list.items, sel.id).length === 0 ? <EmptyState icon="agents" title={t("ag_emptyExec")} /> : execTable(executionsOf(list.items, sel.id), sel.id)}
          </TabPanel>
          <TabPanel idBase={`${tabsId}a`} id="about" active={agentTab === "about"}>
            {agentRow && <dl className="au-kv">
              <Row label={t("ag_colAgent")}><Ltr mono>{agentRow.agentId}</Ltr></Row>
              <Row label={t("ag_colVersion")}><Ltr mono>{agentRow.latestVersion}</Ltr></Row>
              <Row label={t("ag_versions")}><Ltr mono>{agentRow.versions.join(", ")}</Ltr></Row>
              <Row label={t("ag_colRuns")}>{agentRow.runs}</Row>
              <Row label={t("st_succeeded")}>{agentRow.succeeded}</Row>
              <Row label={t("st_failed")}>{agentRow.failed}</Row>
              <Row label={t("st_blocked")}>{agentRow.blocked}</Row>
              <Row label={t("st_running")}>{agentRow.running}</Row>
              <Row label={t("ag_colAwaiting")}>{agentRow.awaitingApproval}</Row>
              <Row label={t("ag_colLast")}>{formatDate(lang, agentRow.lastRunAt)}</Row>
            </dl>}
            <div className="au-banner au-banner--info"><Icon name="info" /><div><small style={{ color: "var(--au-text-1)" }}>{t("ag_aboutNote")}</small></div></div>
          </TabPanel>
        </Drawer>
      )}

      {sel?.kind === "exec" && (
        <ExecutionDrawer key={sel.id} id={sel.id} back={sel.from} onBack={() => setSel(sel.from ? { kind: "agent", id: sel.from } : null)} onClose={() => setSel(null)}
          onChanged={(e) => list.replace((x) => x.id === e.id, e)} />
      )}

      <Drawer open={runOpen} onClose={() => setRunOpen(false)} title={t("ag_runTitle")} closeLabel={t("ui_closePanel")}
        footer={<>
          <Button onClick={() => setRunOpen(false)}>{t("cancel")}</Button>
          <Button variant="primary" type="submit" form="ag-run-form" loading={run.busy} disabled={run.busy || !can("agents.manage")} title={can("agents.manage") ? undefined : "agents.manage"}>{run.busy ? t("running") : t("runAgent")}</Button>
        </>}>
        <p className="au-note">{t("runNote")}</p>
        {!can("agents.manage") && <p className="au-note"><Icon name="lock" size={14} /> agents.manage</p>}
        <form id="ag-run-form" onSubmit={run.submit} className="au-stack">
          <Input label={t("taskId")} inputMode="numeric" value={run.taskId} onChange={(e) => run.setTaskId(e.target.value)} required dir="ltr" />
          <Input label={t("agentId")} hint={t("agentIdHelp")} value={run.agentId} onChange={(e) => run.setAgentId(e.target.value)} required pattern="[a-z][a-z0-9_\-]*" maxLength={100} dir="ltr" />
          <Input label={t("permissions")} value={run.perms} onChange={(e) => run.setPerms(e.target.value)} dir="ltr" />
          <div className="au-field"><label htmlFor="ag-payload">{t("payload")}</label>
            <textarea id="ag-payload" className="au-textarea" value={run.payload} onChange={(e) => run.setPayload(e.target.value)} dir="ltr" spellCheck={false} /></div>
        </form>
        {run.busy && <LoadingState label={t("running")} />}
        {run.local && <div className="au-banner au-banner--error" role="alert"><Icon name="alert" /><div>{run.local}</div></div>}
        <ProblemAlert error={run.err} />
      </Drawer>
    </>
  );
}

export default function AgentsPage() {
  return <RequirePermission permission="agents.read"><AgentsView /></RequirePermission>;
}
