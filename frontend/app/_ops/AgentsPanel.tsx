"use client";
import { useCallback, useEffect, useState } from "react";
import type { FormEvent } from "react";
import { Badge } from "../_design-system/components/Badge";
import type { Tone } from "../_design-system/components/Badge";
import { Button } from "../_design-system/components/Button";
import { Icon } from "../_design-system/components/Icon";
import { EmptyState, LoadingState } from "../_design-system/components/States";
import { companyPath } from "../enterprise/_lib/api-client";
import { BizProblem } from "../enterprise/_lib/biz-ui";
import { formatDate, formatNumber } from "../enterprise/_lib/i18n";
import { canListAgentRuns, canRun, priorityText } from "../enterprise/_lib/legacy-ops-logic";
import { useSession } from "../enterprise/_lib/session";
import { useAction } from "../enterprise/_lib/use-action";
import { useAsync } from "../enterprise/_lib/use-async";

interface Agent { id: number; name: string; purpose: string; is_enabled: boolean; allowed_tools: string[] }
interface Run { id: number; agent_id: number; goal: string; status: string; result: { created_tasks?: { id: number; title: string; priority: string }[] } | null; error_message: string; created_at: string | null; finished_at: string | null }
interface RunResult { execution_id: number; created_tasks?: unknown[]; source?: string }
const RUN_PAGE = 20;
const RUN_TONE: Record<string, Tone> = { completed: "success", running: "info", queued: "neutral", failed: "error" };

/** The classic agent console: roster of the company's agents, a run form (goal -> reviewable tasks) and the latest executions. */
export function AgentsPanel({ onChanged }: { onChanged: () => void }) {
  const { t, lang, client, orgId, can } = useSession();
  const canRoster = can("agents.read"), canRuns = canListAgentRuns(can);
  const [runOffset, setRunOffset] = useState(0);
  const act = useAction();
  const [agentId, setAgentId] = useState("");
  const [goal, setGoal] = useState("");
  const [notice, setNotice] = useState("");
  const fetchAgents = useCallback(() => client.get<Agent[]>(companyPath(orgId as number, "/agents")), [client, orgId]);
  const fetchRuns = useCallback(() => client.get<{ items?: Run[]; total?: number }>(companyPath(orgId as number, "/agent-executions"), { query: { limit: RUN_PAGE, offset: runOffset } }), [client, orgId, runOffset]);
  const agents = useAsync(fetchAgents, orgId !== null && canRoster);
  const runs = useAsync(fetchRuns, orgId !== null && canRuns);
  const roster = agents.data ?? [];
  const enabled = roster.filter((a) => a.is_enabled);
  const runnable = canRun(can) && canRoster;
  const runTotal = Number(runs.data?.total ?? runs.data?.items?.length ?? 0);
  useEffect(() => { if (!agentId && enabled.length) setAgentId(String(enabled[0].id)); }, [enabled.length]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { setAgentId(""); setNotice(""); setRunOffset(0); }, [orgId]);

  async function submit(e: FormEvent) {
    e.preventDefault(); if (act.busy || !agentId || orgId === null) return;
    setNotice("");
    const r = await act.run(() => client.post<RunResult>(companyPath(orgId, `/agents/${agentId}/run`), { body: { goal } }));
    if (r) {
      setNotice(t("ops_a_result", { id: r.execution_id, n: formatNumber(lang, r.created_tasks?.length || 0), source: t(r.source === "openai" ? "ops_p_srcAi" : "ops_p_srcFallback") }));
      setGoal(""); onChanged();
    }
    void agents.reload(); if (canRuns) void runs.reload();   // the classic console refreshed after a failure too
  }

  return (
    <div className="ops-agents">
      <section className="ops-panel" aria-labelledby="ag-run-h">
        <header><span className="ops-panel-icon" aria-hidden="true"><Icon name="agents" size={20} /></span><div><h2 id="ag-run-h">{t("ops_a_title")}</h2><p>{t("ops_a_sub")}</p></div></header>
        {runnable ? (
          <form onSubmit={submit} className="au-stack">
            <div className="au-field"><label htmlFor="ag-agent">{t("ops_a_agent")}</label>
              <select id="ag-agent" className="au-select au-select--field" required value={agentId} onChange={(e) => setAgentId(e.target.value)}>
                {enabled.map((a) => <option key={a.id} value={a.id}>{a.name} — {a.purpose}</option>)}
              </select>
              {agents.data && enabled.length === 0 && <span className="au-field-hint">{t("ops_a_noEnabled")}</span>}</div>
            <div className="au-field"><label htmlFor="ag-goal">{t("ops_a_goal")}</label>
              <textarea id="ag-goal" className="au-textarea" required minLength={5} maxLength={3000} rows={4} value={goal} placeholder={t("ops_a_goalPh")} onChange={(e) => setGoal(e.target.value)} /></div>
            <BizProblem error={act.error} />
            {notice && <p className="ops-ok" role="status"><Icon name="check" size={16} /> {notice}</p>}
            <Button variant="primary" type="submit" loading={act.busy} disabled={!agentId || goal.trim().length < 5}>{act.busy ? t("ops_a_running") : t("ops_a_submit")}</Button>
          </form>
        ) : <p className="au-note"><Icon name="lock" size={14} /> {t("ops_a_noRole")}</p>}
      </section>

      <section className="ops-panel" aria-labelledby="ag-roster-h">
        <header><div><h2 id="ag-roster-h">{t("ops_a_roster")}</h2><p>{t("ops_a_rosterSub")}</p></div></header>
        {agents.status === "loading" && !agents.data ? <LoadingState label={t("loading")} /> : null}
        <BizProblem error={agents.error} onRetry={() => void agents.reload()} />
        {agents.data && roster.length === 0 && <EmptyState icon="agents" title={t("ops_a_rosterEmpty")} />}
        <ul className="ops-roster">{roster.map((a) => (
          <li key={a.id}>
            <div className="ops-roster-head"><strong>{a.name}</strong><Badge tone={a.is_enabled ? "success" : "neutral"}>{t(a.is_enabled ? "ops_a_enabled" : "ops_a_disabled")}</Badge></div>
            <p dir="auto">{a.purpose}</p>
            <div className="ops-tools" aria-label={t("ops_a_tools")}>{(a.allowed_tools ?? []).length === 0 ? <span className="au-note">{t("ops_a_noTools")}</span> : a.allowed_tools.map((x) => <span key={x} className="au-chip-static"><bdi dir="ltr">{x}</bdi></span>)}</div>
          </li>))}</ul>
      </section>

      <section className="ops-panel ops-runs" aria-labelledby="ag-runs-h">
        <header><div><h2 id="ag-runs-h">{t("ops_a_runs")}</h2></div>
          {canRuns && <Button size="sm" onClick={() => void runs.reload()} loading={runs.status === "loading" && !!runs.data} icon={<Icon name="refresh" size={14} />}>{t("ops_a_refresh")}</Button>}</header>
        {!canRuns && <p className="au-note"><Icon name="lock" size={14} /> {t("CT_op_runsForbidden")}</p>}
        {runs.status === "loading" && !runs.data ? <LoadingState label={t("loading")} /> : null}
        <BizProblem error={runs.error} onRetry={() => void runs.reload()} />
        {runs.data && (runs.data.items ?? []).length === 0 && <EmptyState icon="clock" title={t("ops_a_runsEmpty")} />}
        <ul className="ops-runlist">{(runs.data?.items ?? []).map((r) => (
          <li key={r.id}>
            <div className="ops-run-head"><strong><bdi dir="ltr">#{r.id}</bdi></strong><Badge tone={RUN_TONE[r.status] ?? "neutral"}>{t(`ops_rs_${r.status}`) === `ops_rs_${r.status}` ? r.status : t(`ops_rs_${r.status}`)}</Badge>
              <span className="au-note">{r.created_at ? formatDate(lang, r.created_at) : ""}</span></div>
            <p dir="auto">{r.goal}</p>
            {r.error_message && <p className="ops-run-err" dir="auto">{r.error_message}</p>}
            {r.result?.created_tasks && r.result.created_tasks.length > 0 && (
              <details><summary>{t("ops_a_createdTasks", { n: formatNumber(lang, r.result.created_tasks.length) })}</summary>
                <ul>{r.result.created_tasks.map((x) => <li key={x.id}>{x.title} — {priorityText(x.priority, t)}</li>)}</ul></details>)}
          </li>))}</ul>
        {runs.data && runTotal > RUN_PAGE && (
          <div className="pagination-bar">
            <span className="muted" role="status">{t("ops_r_count", { total: formatNumber(lang, runTotal), shown: formatNumber(lang, runs.data.items?.length ?? 0) })}</span>
            <div className="au-inline">
              <Button size="sm" disabled={runs.status === "loading" || runOffset === 0} onClick={() => setRunOffset(Math.max(0, runOffset - RUN_PAGE))}>{t("ops_prev")}</Button>
              <Button size="sm" disabled={runs.status === "loading" || runOffset + RUN_PAGE >= runTotal} onClick={() => setRunOffset(runOffset + RUN_PAGE)}>{t("ops_next")}</Button>
            </div>
          </div>)}
      </section>
    </div>
  );
}
