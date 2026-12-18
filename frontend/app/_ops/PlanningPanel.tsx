"use client";
import { useCallback, useState } from "react";
import type { FormEvent } from "react";
import { Badge } from "../_design-system/components/Badge";
import { Button } from "../_design-system/components/Button";
import { Icon } from "../_design-system/components/Icon";
import { EmptyState, LoadingState } from "../_design-system/components/States";
import { companyPath } from "../enterprise/_lib/api-client";
import { BizProblem } from "../enterprise/_lib/biz-ui";
import { formatDate, formatNumber } from "../enterprise/_lib/i18n";
import { canPlan, priorityText } from "../enterprise/_lib/legacy-ops-logic";
import type { LegacyTask } from "../enterprise/_lib/legacy-ops-logic";
import { useSession } from "../enterprise/_lib/session";
import { useAction } from "../enterprise/_lib/use-action";
import { useAsync } from "../enterprise/_lib/use-async";

interface Briefing {
  as_of?: string; briefing_type?: string;
  business_overview?: { open_tasks?: number; overdue_tasks?: number; customers_total?: number; projects_total?: number; products_total?: number };
  recommendations?: { priority: string; area: string; title: string; suggested_next_step: string; evidence_count: number }[];
  safety?: { read_only?: boolean; actions_executed?: number };
}
interface PlanResult { tasks: LegacyTask[]; source: string; message?: string }
const PRIO_TONE: Record<string, "error" | "warning" | "neutral"> = { high: "error", medium: "warning", low: "neutral" };

function Planner({ onChanged }: { onChanged: () => void }) {
  const { t, lang, client, orgId, role } = useSession();
  const act = useAction();
  const [goal, setGoal] = useState("");
  const [result, setResult] = useState<PlanResult | null>(null);
  const allowed = canPlan(role);

  async function submit(e: FormEvent) {
    e.preventDefault(); if (act.busy || orgId === null) return;
    // same request as the classic form: POST planning/generate {goal}
    const r = await act.run(() => client.post<PlanResult>(companyPath(orgId, "/planning/generate"), { body: { goal } }));
    if (!r) return;
    setResult(r); setGoal(""); onChanged();
  }

  return (
    <section className="ops-panel ops-plan" aria-labelledby="pl-h">
      <header><span className="ops-panel-icon" aria-hidden="true"><Icon name="evolution" size={20} /></span>
        <div><h2 id="pl-h">{t("ops_p_title")}</h2><p>{t("ops_p_sub")}</p></div></header>
      {allowed ? (
        <form onSubmit={submit} className="au-stack">
          <div className="au-field"><label htmlFor="pl-goal">{t("ops_p_goal")}</label>
            <textarea id="pl-goal" className="au-textarea" required minLength={5} rows={5} value={goal} placeholder={t("ops_p_goalPh")} onChange={(e) => setGoal(e.target.value)} />
            <span className="au-field-hint">{t("ops_p_goalHint")}</span></div>
          <BizProblem error={act.error} />
          <Button variant="primary" type="submit" loading={act.busy} disabled={goal.trim().length < 5} icon={<Icon name="plus" size={16} />}>{act.busy ? t("ops_p_running") : t("ops_p_submit")}</Button>
        </form>
      ) : <p className="au-note"><Icon name="lock" size={14} /> {t("ops_p_noRole")}</p>}
      {result && (
        <div className="ops-plan-result" role="status">
          <strong>{t("ops_p_result", { n: formatNumber(lang, result.tasks.length), source: t(result.source === "openai" ? "ops_p_srcAi" : "ops_p_srcFallback") })}</strong>
          <p className="au-note">{t("ops_p_review")}</p>
          <ol>{result.tasks.map((x) => <li key={x.id}><span>{x.title}</span><Badge tone={x.priority === "urgent" ? "error" : x.priority === "high" ? "warning" : "neutral"}>{priorityText(x.priority, t)}</Badge></li>)}</ol>
        </div>
      )}
    </section>
  );
}

function Ceo() {
  const { t, lang, client, orgId } = useSession();
  const fetchBriefing = useCallback(() => client.get<Briefing>(companyPath(orgId as number, "/ai-ceo/briefing")), [client, orgId]);
  const b = useAsync(fetchBriefing, orgId !== null);
  const o = b.data?.business_overview;
  const figures: [string, number | undefined][] = [
    ["ops_ceo_open", o?.open_tasks], ["ops_ceo_overdue", o?.overdue_tasks], ["ops_stat_customers", o?.customers_total],
    ["ops_stat_projects", o?.projects_total], ["ops_stat_products", o?.products_total],
  ];
  return (
    <section className="ops-panel ops-ceo" aria-labelledby="ceo-h">
      <header><span className="ops-panel-icon" aria-hidden="true"><Icon name="pulse" size={20} /></span>
        <div><h2 id="ceo-h">{t("ops_ceo_title")}</h2><p>{t("ops_ceo_sub")}</p></div>
        <Button size="sm" onClick={() => void b.reload()} loading={b.status === "loading" && !!b.data} icon={<Icon name="refresh" size={14} />}>{t("ops_ceo_refresh")}</Button></header>
      {b.status === "loading" && !b.data ? <LoadingState label={t("loading")} /> : null}
      <BizProblem error={b.error} onRetry={() => void b.reload()} />
      {b.data && (<>
        <p className="au-note">{t("ops_ceo_asOf")}: {b.data.as_of ? formatDate(lang, b.data.as_of) : t("ops_none")} · {t("ops_ceo_basis")}</p>
        <dl className="ops-figures">{figures.map(([k, v]) => <div key={k}><dt>{t(k)}</dt><dd>{formatNumber(lang, v ?? 0)}</dd></div>)}</dl>
        <h3>{t("ops_ceo_recs")}</h3>
        {(b.data.recommendations ?? []).length === 0 ? <EmptyState title={t("ops_ceo_noRecs")} /> : (
          <ol className="ops-recs">{(b.data.recommendations ?? []).map((r, i) => (
            <li key={`${r.area}-${i}`}>
              <div className="ops-rec-head"><strong dir="auto">{r.title}</strong><Badge tone={PRIO_TONE[r.priority] ?? "neutral"}>{t(`ops_ceo_prio_${r.priority}`)}</Badge></div>
              <p dir="auto">{r.suggested_next_step}</p>
              <small className="au-note">{t("ops_ceo_area")}: <bdi dir="ltr">{r.area}</bdi> · {t("ops_ceo_evidence")}: {formatNumber(lang, r.evidence_count)}</small>
            </li>))}</ol>)}
        <p className="ops-safety"><Icon name="shield" size={16} /> {b.data.safety?.read_only ? t("ops_ceo_readOnly") : t("ops_ceo_checkSafety")} · {t("ops_ceo_executed", { n: b.data.safety?.actions_executed ?? t("ops_unknown") })}</p>
      </>)}
    </section>
  );
}

export function PlanningPanel({ onChanged }: { onChanged: () => void }) {
  return <div className="ops-split"><Planner onChanged={onChanged} /><Ceo /></div>;
}
