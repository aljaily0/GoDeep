"use client";
import Link from "next/link";
import { useCallback, useState } from "react";
import type { ReactNode } from "react";
import { Badge, StatusIndicator, toneForStatus } from "../_design-system/components/Badge";
import { Button, buttonClass } from "../_design-system/components/Button";
import { EmptyState, ErrorState, LoadingState, UnavailableState } from "../_design-system/components/States";
import { Icon } from "../_design-system/components/Icon";
import { SectionPanel } from "../_design-system/layouts/SectionPanel";
import { fetchAllPages, orgPath } from "./_lib/api-client";
import { ApiProblemError } from "./_lib/api-client";
import { buildAttention, pendingApprovals, summariseExecutions, taskBars } from "./_lib/command-center";
import { formatDate, formatNumber, formatTime } from "./_lib/i18n";
import { useSession } from "./_lib/session";
import type { AgentExecution, Approval, AuditEvent, AuditVerifyResult, KillSwitchState, Page, WorkflowOverview } from "./_lib/types";
import { useAsync } from "./_lib/use-async";
import type { AsyncState } from "./_lib/use-async";
import { PageHeader } from "./_lib/ui";
import { useHealth } from "./_lib/use-shell-data";

const APPROVAL_PAGE = 200, APPROVAL_PAGES = 3, EXEC_WINDOW = 100;

/** Renders the right state for one data source: forbidden / loading / error (with retry) / ready. */
function Source<T>({ perm, res, children }: { perm: string; res: AsyncState<T> & { reload: () => void }; children: (data: T) => ReactNode }) {
  const { t, can, permStatus } = useSession();
  if (permStatus === "loading") return <LoadingState label={t("permLoading")} />;
  if (permStatus === "error") return <EmptyState icon="lock" title={t("permErrorTitle")} />;
  if (!can(perm)) return <EmptyState icon="lock" title={t("cc_forbidden", { p: perm })} />;
  if ((res.status === "loading" || res.status === "idle") && res.data === null) return <LoadingState label={t("loading")} />;
  if (res.status === "error" && res.data === null) {
    const e = res.error;
    return <ErrorState title={t("cc_loadError")} retryLabel={t("retry")} onRetry={res.reload}
      meta={[e.status ? `${e.status} · ${e.title}` : t("networkError"), e.code ? `${t("errorCode")}: ${e.code}` : "", e.correlationId ? `${t("correlationId")}: ${e.correlationId}` : ""].filter(Boolean)} />;
  }
  return <>{children(res.data as T)}</>;
}

function ExecBadge({ status }: { status: string }) {
  const { t } = useSession();
  const k = `st_${status}`; const l = t(k);
  return <Badge tone={toneForStatus(status)}>{l === k ? status : l}</Badge>;
}

export default function CommandCenter() {
  const { t, lang, can, client, orgId, org } = useSession();
  const oid = orgId as number;
  const num = (n: number) => formatNumber(lang, n);

  const overview = useAsync(useCallback(() => client.get<WorkflowOverview>(`/api/companies/${oid}/workflow/overview`), [client, oid]), can("tasks.read"));
  const approvals = useAsync(useCallback(async () => {
    const all = await fetchAllPages((cursor) => client.get<Page<Approval>>(orgPath(oid, "/approvals"), { query: { limit: APPROVAL_PAGE, cursor } }), APPROVAL_PAGES);
    return all;
  }, [client, oid]), can("tasks.read"));
  const execs = useAsync(useCallback(() => client.get<Page<AgentExecution>>(orgPath(oid, "/agent-executions"), { query: { limit: EXEC_WINDOW } }), [client, oid]), can("agents.read"));
  const kill = useAsync(useCallback(() => client.get<KillSwitchState>(orgPath(oid, "/agent-kill-switch")), [client, oid]), can("agents.read"));
  const audit = useAsync(useCallback(() => client.get<Page<AuditEvent>>(orgPath(oid, "/audit-events"), { query: { limit: 6 } }), [client, oid]), can("audit.read"));
  const health = useHealth();

  const [verify, setVerify] = useState<AuditVerifyResult | null>(null);
  const [verifyBusy, setVerifyBusy] = useState(false);
  const [verifyErr, setVerifyErr] = useState<ApiProblemError | null>(null);
  async function runVerify() {
    setVerifyBusy(true); setVerifyErr(null);
    try { setVerify(await client.get<AuditVerifyResult>(orgPath(oid, "/audit-events/verify"))); }
    catch (e) { setVerifyErr(e instanceof ApiProblemError ? e : new ApiProblemError(0, { title: "Error" })); }
    finally { setVerifyBusy(false); }
  }

  const reloadAll = () => { overview.reload(); approvals.reload(); execs.reload(); kill.reload(); audit.reload(); void health.recheck(); };
  const anyLoading = [overview, approvals, execs, kill, audit].some((r) => r.status === "loading");
  const stamps = [overview, approvals, execs, kill, audit].map((r) => r.updatedAt).filter((d): d is Date => !!d);
  const latest = stamps.length ? new Date(Math.max(...stamps.map((d) => d.getTime()))) : null;

  // ---- derived (real data only) ----
  const pending = approvals.data ? pendingApprovals(approvals.data.items) : null;
  const approvalsTrunc = !!approvals.data?.truncated;
  const execSum = execs.data ? summariseExecutions(execs.data.items.slice(0, EXEC_WINDOW)) : null;
  const attention = buildAttention({
    approvals: pending ? pending.length : null, failedExecutions: execSum ? execSum.attention : null, executionWindow: EXEC_WINDOW,
    overdue: overview.data ? overview.data.overdue_count : null, killSwitchActive: kill.data ? kill.data.active : null, integrity: verify,
  });
  const sources = [
    [can("tasks.read"), overview], [can("tasks.read"), approvals], [can("agents.read"), execs], [can("agents.read"), kill],
  ] as const;
  const incomplete = sources.some(([allowed, r]) => !allowed || (r.status === "error" && r.data === null));
  const settled = sources.every(([allowed, r]) => !allowed || r.status === "ready" || r.status === "error");

  return (
    <>
      <PageHeader title={`${t("cc_title")}${org ? ` — ${org.name}` : ""}`}>
        <Button onClick={reloadAll} loading={anyLoading} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
      </PageHeader>
      <p className="muted" style={{ marginBlockStart: -12 }}>{t("cc_subtitle")}{latest && ` · ${t("cc_updated", { t: formatTime(lang, latest) })}`}</p>

      {/* 1. NEEDS ACTION: the first thing a person reads. Severity-ordered; each row drills down. */}
      <SectionPanel id="cc-attn" title={t("cc_attention")}
        actions={attention.length > 0 ? <Badge tone={attention.some((a) => a.severity === "critical") ? "error" : "warning"}>{num(attention.length)}</Badge> : undefined}>
        {!settled ? <LoadingState label={t("loading")} />
          : attention.length === 0 ? (
            <div className="au-state" role="status"><StatusIndicator tone={incomplete ? "warning" : "success"} label={t("cc_attentionNone")} />
              {incomplete && <span className="au-state-meta">{t("cc_loadError")}</span>}</div>)
          : <ul className="cc-list">{attention.map((a) => (
              <li key={a.id} className="cc-row">
                <span><StatusIndicator tone={a.severity === "critical" ? "error" : "warning"}
                  label={`${a.count !== null ? `${num(a.count)}${a.id === "approvals" && approvalsTrunc ? "+" : ""} ` : ""}${t(a.labelKey, a.params)}`} /></span>
                <Link href={a.href} className={buttonClass("secondary", "sm")}>{t("cc_review")}<Icon name="chevronRight" size={14} className="au-mirror" /></Link>
              </li>))}</ul>}
      </SectionPanel>

      <div className="cc-cols" style={{ marginBlockStart: "var(--au-space-4)" }}>
        {/* 2. DECISION QUEUE */}
        <SectionPanel id="cc-queue" title={t("cc_decisionQueue")} description={t("cc_decisionQueueDesc")}
          actions={<Link href="/enterprise/approvals" className={buttonClass("ghost", "sm")}>{t("cc_openApprovals")}</Link>}>
          <Source perm="tasks.read" res={approvals}>{() => !pending || pending.length === 0
            ? <EmptyState title={t("cc_noPending")} />
            : <>
              <ul className="cc-list">{pending.slice(0, 6).map((a) => (
                <li key={a.id} className="cc-row">
                  <span><strong>{a.operation}</strong><small>{a.target_type} · {a.target_id}</small>
                    <small>{t("cc_requestedBy", { u: a.requested_by })}{a.expires_at ? ` · ${t("cc_expires", { t: formatDate(lang, a.expires_at) })}` : ""}</small></span>
                  <Badge tone="warning">{t("st_pending")}</Badge>
                </li>))}</ul>
              <div className="cc-foot"><span>{num(pending.length)}{approvalsTrunc ? "+" : ""} · {approvalsTrunc ? t("cc_pendingFootTrunc", { n: APPROVAL_PAGE * APPROVAL_PAGES }) : t("cc_pendingFoot", { n: approvals.data?.items.length ?? 0 })}</span></div>
            </>}</Source>
        </SectionPanel>

        {/* 3. WORKFLOW */}
        <SectionPanel id="cc-work" title={t("cc_workload")} description={t("cc_workloadDesc")}
          actions={<Link href="/enterprise/tasks" className={buttonClass("ghost", "sm")}>{t("cc_openTasks")}</Link>}>
          <Source perm="tasks.read" res={overview}>{(o) => {
            const { bars, total } = taskBars(o);
            return total === 0 ? <EmptyState title={t("empty")} /> : <>
              <div role="list">{bars.map((b) => (
                <Link key={b.status} role="listitem" href="/enterprise/tasks" className="cc-linkrow" aria-label={`${t(`st_${b.status}`)}: ${num(b.count)}`}>
                  <span>{t(`st_${b.status}`)}</span>
                  <span className="cc-bar" aria-hidden="true"><span style={{ width: `${b.pct}%` }} /></span>
                  <span className="au-num">{num(b.count)}</span>
                </Link>))}</div>
              <div className="cc-foot"><span>{t("cc_total")}: {num(total)}</span>
                {o.overdue_count > 0 ? <Badge tone="warning">{t("cc_overdue")}: {num(o.overdue_count)}</Badge> : <span>{t("cc_overdue")}: {num(0)}</span>}</div>
            </>;
          }}</Source>
        </SectionPanel>
      </div>

      <div className="cc-cols">
        {/* 4. AGENTS */}
        <SectionPanel id="cc-agents" title={t("cc_agents")} description={t("cc_agentsDesc")}
          actions={<Link href="/enterprise/agents" className={buttonClass("ghost", "sm")}>{t("cc_openAgents")}</Link>}>
          <Source perm="agents.read" res={kill}>{(k) => (
            <div className="cc-row" style={{ borderBottom: 0, paddingBlockStart: 0 }}>
              <span><strong>{t("cc_killSwitch")}</strong>
                <small>{t("cc_persist", { v: k.persistence })}{k.global_active !== null ? ` · ${t("cc_killGlobal", { v: k.global_active ? t("cc_killOn") : t("cc_killOff") })}` : ""}</small></span>
              <StatusIndicator tone={k.active ? "error" : "success"} label={k.active ? t("cc_killOn") : t("cc_killOff")} />
            </div>)}</Source>
          <Source perm="agents.read" res={execs}>{(page) => {
            const items = page.items; const sm = summariseExecutions(items);
            return items.length === 0 ? <EmptyState title={t("cc_noExec")} /> : <>
              <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBlock: 8 }}>
                <Badge tone="warning">{t("cc_running")}: {num(sm.running)}</Badge><Badge tone="success">{t("cc_succeeded")}: {num(sm.succeeded)}</Badge>
                <Badge tone={sm.failed ? "error" : "neutral"}>{t("cc_failed")}: {num(sm.failed)}</Badge><Badge tone={sm.blocked ? "error" : "neutral"}>{t("cc_blocked")}: {num(sm.blocked)}</Badge>
              </div>
              <div className="muted" style={{ fontSize: "var(--au-fs-xs)" }}>{t("cc_latestOnly", { n: Math.min(items.length, EXEC_WINDOW) })}{page.next_cursor ? " +" : ""}</div>
              <h3 style={{ fontSize: "var(--au-fs-sm)", margin: "12px 0 4px" }}>{t("cc_recentExec")}</h3>
              <ul className="cc-list">{items.slice(0, 5).map((e) => (
                <li key={e.id} className="cc-row"><span><strong>#{e.id} · {e.agent_id}</strong><small>{formatDate(lang, e.created_at)}</small></span><ExecBadge status={e.status} /></li>))}</ul>
            </>;
          }}</Source>
        </SectionPanel>

        {/* 5. ASSURANCE */}
        <SectionPanel id="cc-assure" title={t("cc_assurance")} description={t("cc_assuranceDesc")}
          actions={<Link href="/enterprise/audit" className={buttonClass("ghost", "sm")}>{t("cc_openAudit")}</Link>}>
          {can("audit.read") && (
            <div style={{ marginBlockEnd: 12 }}>
              <Button onClick={() => void runVerify()} loading={verifyBusy} icon={<Icon name="verify" size={16} />}>{verifyBusy ? t("cc_verifying") : t("cc_verify")}</Button>
              <div style={{ marginBlockStart: 8 }} aria-live="polite">
                {verifyErr ? <ErrorState title={t("cc_loadError")} meta={[verifyErr.title]} />
                  : verify ? (verify.valid
                    ? <StatusIndicator tone="success" label={t("cc_verifyOk", { n: num(verify.checked) })} />
                    : <StatusIndicator tone="error" label={t("cc_verifyBad", { seq: verify.first_invalid_seq ?? "?" })} />)
                  : <span className="muted" style={{ fontSize: "var(--au-fs-xs)" }}>{t("cc_verifyNotRun")}</span>}
                {verify?.valid && verify.sealed !== undefined && <div className="muted" style={{ fontSize: "var(--au-fs-xs)" }}>{t("cc_verifySealed", { v: verify.sealed ? "✓" : "✗" })}</div>}
              </div>
            </div>)}
          <h3 style={{ fontSize: "var(--au-fs-sm)", margin: "4px 0" }}>{t("cc_recentAudit")}</h3>
          <Source perm="audit.read" res={audit}>{(p) => p.items.length === 0 ? <EmptyState title={t("cc_noAudit")} /> : (
            <ul className="cc-list">{p.items.map((e) => (
              <li key={String(e.id)} className="cc-row"><span><strong className="ent-mono">{e.action}</strong>
                <small>#{e.seq} · {formatDate(lang, e.occurred_at)}{e.target_type ? ` · ${e.target_type}` : ""}</small></span></li>))}</ul>)}</Source>
        </SectionPanel>
      </div>

      {/* 6. PLATFORM: real probes + honest unavailable states (no endpoint exists for the rest) */}
      <SectionPanel id="cc-platform" title={t("cc_platform")} description={t("cc_platformDesc")}>
        <div style={{ display: "flex", gap: 24, flexWrap: "wrap", marginBlockEnd: 16 }}>
          <span><span className="muted">{t("cc_apiLive")}: </span>
            <StatusIndicator tone={health.state === "down" ? "error" : health.live ? "success" : "neutral"} label={health.live ? `${t("healthOk")}${health.live.version ? ` · v${health.live.version}` : ""}` : health.state === "checking" ? t("healthChecking") : t("healthDown")} /></span>
          <span><span className="muted">{t("cc_dbReady")}: </span>
            <StatusIndicator tone={health.ready ? "success" : health.state === "checking" ? "neutral" : "error"} label={health.ready ? t("healthOk") : health.state === "checking" ? t("healthChecking") : t("healthDegraded")} /></span>
        </div>
        <div className="cc-unavail-grid">
          {(["cc_infraHealth", "cc_modelAvail", "cc_resources"] as const).map((k) => (
            <UnavailableState key={k} title={t(k)} badge={<Badge tone="warning">{t("cc_unavailableTitle")}</Badge>}>{t("cc_noBackend")}</UnavailableState>))}
        </div>
      </SectionPanel>
    </>
  );
}
