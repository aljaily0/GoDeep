"use client";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { Banner } from "../../_design-system/components/Banner";
import { toneForStatus } from "../../_design-system/components/Badge";
import { Button } from "../../_design-system/components/Button";
import { DataTable } from "../../_design-system/components/DataTable";
import { Icon } from "../../_design-system/components/Icon";
import { KeyValueList } from "../../_design-system/components/KeyValueList";
import { MetricCard } from "../../_design-system/components/MetricCard";
import { ProgressSteps } from "../../_design-system/components/ProgressSteps";
import { SkeletonGroup } from "../../_design-system/components/Skeleton";
import { EmptyState, ErrorState, UnavailableState } from "../../_design-system/components/States";
import { StatusPill } from "../../_design-system/components/StatusPill";
import { TimelineGroup, TimelineItem } from "../../_design-system/components/Timeline";
import { ApiProblemError, companyPath, fetchAllPages, orgPath } from "../_lib/api-client";
import { Ltr } from "../_lib/centre-ui";
import {
  REFRESH_MS, SOURCE_IDS, approvalFigures, buildAttention, coverage, dataAsOf, gateSources, journeyFigures, journeySteps,
  pendingApprovals, shouldAutoRefresh, summariseExecutions, taskCounts,
} from "../_lib/command-center";
import type { SourceId } from "../_lib/command-center";
import { stageLabelKey, stageMeta } from "../_lib/engineering-logic";
import type { JourneySummary } from "../_lib/engineering-logic";
import { formatDate, formatNumber, formatTime } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import { stamp } from "../_lib/time";
import type { AgentExecution, Approval, AuditEvent, AuditVerifyResult, KillSwitchState, Page, Task, WorkflowOverview } from "../_lib/types";
import { PageHeader } from "../_lib/ui";
import { useAsync } from "../_lib/use-async";
import { useHealth } from "../_lib/use-shell-data";
import { Section, Source } from "./blocks";
import "./command-center.css";

const PENDING_PAGE = 200, PENDING_PAGES = 3, EXEC_WINDOW = 100, JOURNEY_WINDOW = 25, RECENT_TASKS = 8, AUDIT_EVENTS = 6;
/** Sources feeding the attention zone. */
const ATTENTION_SOURCES: SourceId[] = ["approvalSummary", "overview", "journeys", "executions", "kill"];
const SEVERITY_TONE = { critical: "error", warning: "warning", info: "info" } as const;

export function CommandCenter() {
  const { t, lang, can, client, orgId, org, me, permStatus } = useSession();
  const oid = orgId as number;
  const num = (n: number) => formatNumber(lang, n);
  const statusText = (key: string, raw: string) => { const l = t(key); return l === key ? raw : l; };
  const gate = gateSources(permStatus, can);
  const on = (id: SourceId) => orgId !== null && gate[id];

  const overview = useAsync(useCallback(() => client.get<WorkflowOverview>(companyPath(oid, "/workflow/overview")), [client, oid]), on("overview"));
  const approvalSummary = useAsync(useCallback(() => client.get<{ counts: Record<string, number>; total: number }>(orgPath(oid, "/approvals/summary")), [client, oid]), on("approvalSummary"));
  const pendingList = useAsync(useCallback(() => fetchAllPages(
    (cursor) => client.get<Page<Approval>>(orgPath(oid, "/approvals"), { query: { status: "pending", limit: PENDING_PAGE, cursor } }), PENDING_PAGES), [client, oid]), on("pendingList"));
  const recentTasks = useAsync(useCallback(() => client.get<Page<Task>>(orgPath(oid, "/tasks"), { query: { limit: RECENT_TASKS } }), [client, oid]), on("recentTasks"));
  const journeys = useAsync(useCallback(() => client.get<Page<JourneySummary>>(orgPath(oid, "/engineering/tasks"), { query: { limit: JOURNEY_WINDOW } }), [client, oid]), on("journeys"));
  const executions = useAsync(useCallback(() => client.get<Page<AgentExecution>>(orgPath(oid, "/agent-executions"), { query: { limit: EXEC_WINDOW } }), [client, oid]), on("executions"));
  const kill = useAsync(useCallback(() => client.get<KillSwitchState>(orgPath(oid, "/agent-kill-switch")), [client, oid]), on("kill"));
  const audit = useAsync(useCallback(() => client.get<Page<AuditEvent>>(orgPath(oid, "/audit-events"), { query: { limit: AUDIT_EVENTS } }), [client, oid]), on("audit"));
  const health = useHealth(REFRESH_MS);
  const sources = { overview, approvalSummary, pendingList, recentTasks, journeys, executions, kill, audit };

  const [verify, setVerify] = useState<AuditVerifyResult | null>(null);
  const [verifyBusy, setVerifyBusy] = useState(false);
  const [verifyErr, setVerifyErr] = useState<ApiProblemError | null>(null);
  async function runVerify() {
    setVerifyBusy(true); setVerifyErr(null);
    try { setVerify(await client.get<AuditVerifyResult>(orgPath(oid, "/audit-events/verify"))); }
    catch (e) { setVerifyErr(e instanceof ApiProblemError ? e : new ApiProblemError(0, { title: "Error" })); }
    finally { setVerifyBusy(false); }
  }

  // ---- refresh: only sources this role may call; `reload` of a disabled source would still hit the endpoint ----
  const busy = SOURCE_IDS.some((id) => gate[id] && sources[id].status === "loading");
  const [auto, setAuto] = useState(true);
  const lastAt = useRef(Date.now());
  const refreshRef = useRef<() => void>(() => {});
  refreshRef.current = () => {
    lastAt.current = Date.now();
    for (const id of SOURCE_IDS) if (on(id)) void sources[id].reload();
    void health.recheck();
  };
  const busyRef = useRef(busy);
  busyRef.current = busy;
  useEffect(() => {
    const tick = () => {
      if (shouldAutoRefresh({ enabled: auto, visible: document.visibilityState === "visible", busy: busyRef.current, lastAt: lastAt.current, now: Date.now() })) refreshRef.current();
    };
    const id = window.setInterval(tick, 5_000);
    document.addEventListener("visibilitychange", tick);
    return () => { window.clearInterval(id); document.removeEventListener("visibilitychange", tick); };
  }, [auto]);

  // ---- derived (real data only) ----
  const now = new Date();
  const jf = journeys.data ? journeyFigures(journeys.data.items) : null;
  const execSum = executions.data ? summariseExecutions(executions.data.items) : null;
  const attention = buildAttention({
    approvals: approvalFigures(approvalSummary.data, pendingList.data, me?.id ?? null, now),
    overview: overview.data,
    journeys: jf ? { figures: jf, window: JOURNEY_WINDOW } : null,
    executions: execSum ? { summary: execSum, window: EXEC_WINDOW } : null,
    kill: kill.data, integrity: verify,
  });
  const cov = coverage(ATTENTION_SOURCES, gate, sources);
  const names = (ids: SourceId[]) => ids.map((i) => t(`CC_src_${i}`)).join(lang === "ar" ? "، " : ", ");
  const asOf = dataAsOf(SOURCE_IDS.filter((id) => gate[id]).map((id) => sources[id].updatedAt));
  const stepLabels = { done: t("CC_step_done"), current: t("CC_step_current"), upcoming: t("CC_step_upcoming"), blocked: t("CC_step_blocked"), failed: t("CC_step_failed") };
  const healthWord = (ok: boolean, bad: string) => health.state === "checking"
    ? <StatusPill label={t("healthChecking")} />
    : <StatusPill tone={ok ? "success" : "error"} label={ok ? t("healthOk") : bad} />;

  return (
    <div className="ccx">
      <PageHeader title={`${t("CC_title")}${org ? ` — ${org.name}` : ""}`} description={t("CC_subtitle")}>
        <Button onClick={() => setAuto((a) => !a)}>{auto ? t("CC_pause") : t("CC_resume")}</Button>
        <Button variant="primary" onClick={() => refreshRef.current()} loading={busy} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
      </PageHeader>
      <p className="ccx-fresh">
        {asOf ? t("CC_asOf", { t: formatTime(lang, asOf) }) : t("CC_notLoaded")}
        {" · "}{auto ? t("CC_autoOn", { n: num(REFRESH_MS / 1000) }) : t("CC_autoOff")}
      </p>

      {/* 1. Needs my attention */}
      <Section id="ccx-attn" title={t("CC_attention")} description={t("CC_attentionDesc")}>
        {permStatus === "loading" ? <SkeletonGroup label={t("permLoading")} lines={4} />
          : permStatus === "error" ? <EmptyState icon="lock" title={t("permErrorTitle")} />
          : cov.excluded.length === ATTENTION_SOURCES.length ? <EmptyState icon="lock" title={t("CC_nothingToCheck")} />
          : <div className="ccx-stack">
            {cov.failed.length > 0 && <Banner tone="error" live actions={<Button size="sm" onClick={() => refreshRef.current()}>{t("retry")}</Button>}>{t("CC_couldNotCheck", { s: names(cov.failed) })}</Banner>}
            {cov.stale.length > 0 && <Banner tone="warning" live>{t("CC_staleData", { s: names(cov.stale) })}</Banner>}
            {attention.length > 0 && <>
              <p className="au-sr-only" role="status">{t("CC_attentionCount", { n: num(attention.length) })}</p>
              <ul className="ccx-attn">{attention.map((a) => (
                <li key={a.id}>
                  <Link href={a.href} className={`ccx-attn-item ccx-attn-item--${a.severity}`}>
                    <span className="ccx-attn-count">{a.count === null ? <Icon name="alert" size={22} /> : num(a.count)}</span>
                    <span className="ccx-attn-text">
                      <strong>{t(a.labelKey)}</strong>
                      {a.notes.map((n) => <small key={n.key}>{t(n.key, { n: num(n.params.n) })}</small>)}
                    </span>
                    <StatusPill tone={SEVERITY_TONE[a.severity]} label={t(`CC_sev_${a.severity}`)} />
                    <Icon name="chevronRight" size={16} className="au-mirror" />
                  </Link>
                </li>))}</ul>
            </>}
            {cov.loading ? <SkeletonGroup label={t("loading")} lines={2} />
              : attention.length === 0 && cov.failed.length === 0 && <EmptyState icon="inbox" title={t("CC_allClear")} />}
            {cov.excluded.length > 0 && <p className="ccx-note">{t("CC_notIncluded", { s: names(cov.excluded) })}</p>}
          </div>}
      </Section>

      {/* 2. Operational status: real probes plus honest "not available" */}
      <Section id="ccx-status" title={t("CC_status")} description={t("CC_statusDesc")}>
        <div className="ccx-cols">
          <KeyValueList emptyLabel={t("CC_notReported")} items={[
            { id: "api", label: t("CC_api"), value: <>{healthWord(!!health.live, t("healthDown"))}{health.live?.version ? <> <Ltr>v{health.live.version}</Ltr></> : null}</> },
            { id: "db", label: t("CC_db"), value: healthWord(!!health.ready, health.state === "down" ? t("healthDown") : t("healthDegraded")) },
          ]} />
          <Source id="kill" allowed={gate.kill} res={kill} lines={2}>{(k) => (
            <KeyValueList emptyLabel={t("CC_notReported")} items={[
              { id: "kill", label: t("CC_kill"), value: <StatusPill tone={k.active ? "error" : "success"} label={k.active ? t("CC_killOn") : t("CC_killOff")} /> },
              { id: "global", label: t("CC_killGlobal"), value: k.global_active === null ? null : <StatusPill tone={k.global_active ? "error" : "success"} label={k.global_active ? t("CC_killOn") : t("CC_killOff")} /> },
              { id: "store", label: t("CC_killStore"), value: k.persistence },
            ]} />)}</Source>
        </div>
        <div className="ccx-unavail">
          {([["CC_infra", "CC_noEndpoint"], ["CC_models", "CC_noEndpoint"], ["CC_resources", "CC_noEndpoint"], ["CC_realtime", "CC_noStream"]] as const).map(([title, reason]) => (
            <UnavailableState key={title} title={`${t(title)}: ${t("CC_unavailable")}`} reason={t(reason)} />))}
        </div>
      </Section>

      {/* 3. Work in flight */}
      <Section id="ccx-work" title={t("CC_work")} href="/enterprise/tasks" linkLabel={t("CC_openTasks")}
        description={overview.data ? t("CC_workDesc", { n: num(taskCounts(overview.data).total) }) : undefined}>
        <Source id="overview" allowed={gate.overview} res={overview}>{(o) => (
          <div className="ccx-metrics">
            {taskCounts(o).items.map((c) => <MetricCard key={c.status} label={t(`st_${c.status}`)} value={num(c.count)} href="/enterprise/tasks" />)}
          </div>)}</Source>
      </Section>

      <div className="ccx-cols">
        <Section id="ccx-queue" title={t("CC_queue")} description={t("CC_queueDesc")} href="/enterprise/approvals" linkLabel={t("CC_openApprovals")}>
          <Source id="pendingList" allowed={gate.pendingList} res={pendingList}>{(list) => {
            const open = pendingApprovals(list.items, now);
            return open.length === 0 ? <EmptyState title={t(list.items.length ? "CC_queueOnlyExpired" : "CC_queueEmpty")} /> : (
              <ul className="ccx-list">{open.slice(0, 5).map((a) => (
                <li key={a.id} className="ccx-row">
                  <span>
                    <strong><Ltr>{a.operation}</Ltr></strong>
                    <small><Ltr>{a.target_type} · {a.target_id}</Ltr></small>
                    <small>{t("CC_requestedBy")} <Ltr>#{a.requested_by}</Ltr>{a.expires_at ? ` · ${t("CC_expires", { t: formatDate(lang, a.expires_at) })}` : ""}</small>
                  </span>
                  <StatusPill tone="warning" label={t("st_pending")} />
                </li>))}</ul>);
          }}</Source>
        </Section>

        <Section id="ccx-tasks" title={t("CC_recentTasks")} href="/enterprise/tasks" linkLabel={t("CC_openTasks")}>
          <Source id="recentTasks" allowed={gate.recentTasks} res={recentTasks}>{(p) => p.items.length === 0
            ? <EmptyState title={t("CC_noTasks")} />
            : <DataTable<Task> caption={t("CC_recentTasks")} rows={p.items} rowKey={(r) => r.id} columns={[
              { key: "title", header: t("CC_task"), cell: (r) => <span className="ccx-cell"><bdi>{r.title}</bdi>
                <small><Ltr>#{r.id}</Ltr>{r.due_at ? ` · ${t("CC_due", { t: formatDate(lang, r.due_at) })}` : ""}</small></span> },
              { key: "status", header: t("status"), cell: (r) => <StatusPill tone={toneForStatus(r.status)} label={statusText(`st_${r.status}`, r.status)} /> },
              { key: "priority", header: t("priority"), cell: (r) => statusText(`pr_${r.priority}`, r.priority) },
            ]} />}</Source>
        </Section>

        <Section id="ccx-journeys" title={t("CC_journeys")} description={t("CC_journeysDesc", { n: num(JOURNEY_WINDOW) })} href="/enterprise/engineering" linkLabel={t("CC_openJourneys")}>
          <Source id="journeys" allowed={gate.journeys} res={journeys}>{(p) => {
            const list = journeyFigures(p.items).inProgress;
            return list.length === 0 ? <EmptyState title={t("CC_noJourneys")} /> : (
              <ul className="ccx-list">{list.slice(0, 4).map((j) => (
                <li key={j.task_id} className="ccx-journey">
                  <div className="ccx-journey-head">
                    <Link href={`/enterprise/engineering/${j.task_id}`}><bdi>{j.title}</bdi> <Ltr>#{j.task_id}</Ltr></Link>
                    <StatusPill tone={stageMeta(j.stage).tone} label={t(stageLabelKey(j.stage))} />
                  </div>
                  <ProgressSteps label={t("CC_journeyProgress", { id: j.task_id })} stateLabels={stepLabels}
                    steps={journeySteps(j.stage).map((s) => ({ id: s.group, label: t(`CC_group_${s.group}`), state: s.state }))} />
                </li>))}</ul>);
          }}</Source>
        </Section>

        <Section id="ccx-exec" title={t("CC_executions")} description={t("CC_executionsDesc", { n: num(EXEC_WINDOW) })} href="/enterprise/agents" linkLabel={t("CC_openAgents")}>
          <Source id="executions" allowed={gate.executions} res={executions}>{(p) => {
            const sm = summariseExecutions(p.items);
            return p.items.length === 0 ? <EmptyState title={t("CC_noExecutions")} /> : <>
              <div className="ccx-pills">
                <StatusPill tone="info" label={`${t("CC_running")}: ${num(sm.running)}`} />
                <StatusPill tone="success" label={`${t("CC_succeeded")}: ${num(sm.succeeded)}`} />
                <StatusPill tone={sm.failed ? "error" : "neutral"} label={`${t("CC_failed")}: ${num(sm.failed)}`} />
                <StatusPill tone={sm.blocked ? "error" : "neutral"} label={`${t("CC_blocked")}: ${num(sm.blocked)}`} />
              </div>
              <ul className="ccx-list">{p.items.slice(0, 5).map((e) => (
                <li key={e.id} className="ccx-row">
                  <span><strong><Ltr>#{e.id} · {e.agent_id}</Ltr></strong><small>{formatDate(lang, e.created_at)}</small></span>
                  <StatusPill tone={toneForStatus(e.status)} label={statusText(`st_${e.status}`, e.status)} />
                </li>))}</ul>
            </>;
          }}</Source>
        </Section>
      </div>

      {/* 4. Evidence */}
      <Section id="ccx-audit" title={t("CC_audit")} description={t("CC_auditDesc")} href={gate.audit ? "/enterprise/audit" : undefined} linkLabel={t("CC_openAudit")}>
        {gate.audit && (
          <div className="ccx-verify">
            <Button onClick={() => void runVerify()} loading={verifyBusy} icon={<Icon name="verify" size={16} />}>{verifyBusy ? t("CC_verifying") : t("CC_verify")}</Button>
            <div aria-live="polite">
              {verifyErr ? <ErrorState title={t("CC_loadError")} meta={[verifyErr.title]} />
                : !verify ? <span className="ccx-note">{t("CC_verifyNotRun")}</span>
                : <div className="ccx-pills">
                  <StatusPill tone={verify.valid ? "success" : "error"} label={verify.valid ? t("CC_verifyOk", { n: num(verify.checked) }) : t("CC_verifyBad", { seq: verify.first_invalid_seq ?? "?" })} />
                  {verify.valid && verify.sealed !== undefined && <StatusPill tone={verify.sealed ? "success" : "warning"} label={t(verify.sealed ? "CC_sealed" : "CC_notSealed")} />}
                </div>}
            </div>
          </div>)}
        <Source id="audit" allowed={gate.audit} res={audit}>{(p) => p.items.length === 0 ? <EmptyState title={t("CC_noAudit")} /> : (
          <TimelineGroup id="ccx-audit-latest" title={t("CC_latest")}>
            {p.items.map((e) => (
              <TimelineItem key={String(e.id)} time={stamp(e.occurred_at)}>
                <Ltr mono>{e.action}</Ltr>
                <small className="ccx-note"><Ltr>#{e.seq}{e.target_type ? ` · ${e.target_type}` : ""}</Ltr></small>
              </TimelineItem>))}
          </TimelineGroup>)}</Source>
      </Section>
    </div>
  );
}
