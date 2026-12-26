"use client";
import { useCallback } from "react";
import { Badge } from "../../../_design-system/components/Badge";
import { EmptyState, LoadingState } from "../../../_design-system/components/States";
import { TimelineGroup, TimelineItem } from "../../../_design-system/components/Timeline";
import { Button } from "../../../_design-system/components/Button";
import { Icon } from "../../../_design-system/components/Icon";
import { orgPath } from "../../_lib/api-client";
import { Ltr, StatusTag, UserRef } from "../../_lib/centre-ui";
import {
  changeKey, changeTone, checkStatusKey, checkTone, evidenceRows, eventFactLabelKey, eventFacts, eventTitleKey, eventTone, formatElapsed,
  groupEventsByDay, normalizeChecks, normalizeFinding, planView, securityFindings, severityTone, shortDigest, stageHintKey, verdictKey, verdictTone,
} from "../../_lib/engineering-logic";
import type { ChangesDoc, ExecutionObj, Journey, TaskEvent } from "../../_lib/engineering-logic";
import { stamp } from "../../_lib/time";
import { formatDate } from "../../_lib/i18n";
import { useSession } from "../../_lib/session";
import { ProblemAlert } from "../../_lib/ui";
import { useAsync } from "../../_lib/use-async";
import type { ApiProblemError } from "../../_lib/api-client";
import { BulletList, Fetched, Kv, Mono, StageBadge } from "./common";
import type { Res } from "./common";
import { DiffViewer } from "./DiffViewer";

/** Lazily loaded GET under the organization; `key` (stage, execution, plan version) re-fetches when the journey moves on. */
function useGet<T>(path: string | null, key: string): Res<T> {
  const { client, orgId } = useSession();
  const fn = useCallback(() => client.get<T>(orgPath(orgId as number, path as string)), [client, orgId, path, key]); // eslint-disable-line react-hooks/exhaustive-deps
  return useAsync(fn, path !== null && orgId !== null);
}
const eidOf = (j: Journey) => j.execution?.execution_id ?? j.latest_execution_id ?? null;
function When({ iso }: { iso: string | null | undefined }) {
  const { lang } = useSession();
  return <>{formatDate(lang, iso)}</>;
}
const when = (iso: string | null | undefined) => <When iso={iso} />;
const asStr = (v: unknown): string => (typeof v === "string" ? v : typeof v === "number" ? String(v) : "");
const asList = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);

// ------------------------------------------------------------------------------------------------ overview
export function OverviewSection({ journey: j }: { journey: Journey }) {
  const { t } = useSession();
  return (
    <div className="au-stack">
      <p className="eng-guarantee"><Icon name="shield" size={16} />{t("ENG_ov_guarantee")}</p>
      <div className="eng-grid">
        <section className="eng-card" aria-labelledby="ov-req">
          <h3 id="ov-req">{t("ENG_ov_request")}</h3>
          <p className="eng-text">{j.request?.text || "\u2014"}</p>
          <dl className="au-kv" style={{ marginBlockStart: 12 }}>
            <Kv label={t("ENG_ov_requestedBy")}>{j.request?.requested_by != null ? <UserRef id={j.request.requested_by} /> : "\u2014"}</Kv>
            <Kv label={t("ENG_ov_created")}>{when(j.request?.created_at)}</Kv>
          </dl>
        </section>
        <section className="eng-card" aria-labelledby="ov-state">
          <h3 id="ov-state">{t("ENG_ov_state")}</h3>
          <p className="eng-row" style={{ marginBlockEnd: 8 }}><StageBadge stage={j.stage} /></p>
          <p className="eng-muted">{t(stageHintKey(j.stage))}</p>
          <dl className="au-kv" style={{ marginBlockStart: 12 }}>
            <Kv label={t("ENG_ov_repo")}>{j.repository ? <>{j.repository.name} <Mono>#{j.repository.id}</Mono></> : "\u2014"}</Kv>
            <Kv label={t("ENG_ov_state")}><Mono>{j.journey_state}</Mono></Kv>
            <Kv label={t("ENG_ov_plan")}>{j.plan ? <><Mono>v{j.plan.version}</Mono> <StatusTag status={j.plan.status} /></> : t("ENG_ov_noPlan")}</Kv>
          </dl>
        </section>
        <section className="eng-card" aria-labelledby="ov-rev">
          <h3 id="ov-rev">{t("ENG_ov_review")}</h3>
          {j.review ? (
            <dl className="au-kv">
              <Kv label={t("ENG_ov_review")}><Badge tone={j.review.decision === "accepted" ? "success" : "error"}>{j.review.decision === "accepted" ? t("ENG_ov_accepted") : t("ENG_ov_rejectedR")}</Badge></Kv>
              <Kv label={t("ENG_ov_by")}>{j.review.by != null ? <UserRef id={j.review.by} /> : "\u2014"}</Kv>
              <Kv label={t("ENG_ap_decidedAt")}>{when(j.review.at)}</Kv>
              <Kv label={t("ENG_ov_comment")}>{j.review.comment || "\u2014"}</Kv>
            </dl>
          ) : <p className="eng-muted">{t("ENG_ov_noReview")}</p>}
        </section>
      </div>
      {j.analysis?.error && <div className="eng-banner eng-banner--error" role="alert"><Icon name="alert" size={16} />{t("ENG_an_error")}: <Mono>{j.analysis.error}</Mono></div>}
      {j.execution?.error && <div className="eng-banner eng-banner--error" role="alert"><Icon name="alert" size={16} />{t("ENG_ex_error")}: <Mono>{j.execution.error}</Mono></div>}
    </div>
  );
}

// ------------------------------------------------------------------------------------------------ AI analysis
export function AnalysisSection({ journey: j }: { journey: Journey }) {
  const { t } = useSession();
  const a = j.analysis, i = j.interpretation;
  if (!a && !i) return <EmptyState icon="inbox" title={t("ENG_an_none")} />;
  const withheld = !!(i && (i as Record<string, unknown>).content_withheld);
  const reqs = asList(i?.requirements) as Record<string, unknown>[];
  const inspections = asList(i?.inspection_requests) as Record<string, unknown>[];
  return (
    <div className="au-stack">
      {a && (
        <section className="eng-card">
          <dl className="au-kv">
            <Kv label={t("ENG_an_status")}><StatusTag status={a.status} /></Kv>
            <Kv label={t("ENG_an_workflow")}>{a.workflow_stage ? <Mono>{a.workflow_stage}</Mono> : "\u2014"}</Kv>
            {a.error && <Kv label={t("ENG_an_error")}><Mono>{a.error}</Mono></Kv>}
          </dl>
        </section>
      )}
      {withheld && <p className="eng-banner eng-banner--warn" role="note">{t("ENG_an_withheld")}</p>}
      {i && !withheld && (
        <div className="eng-grid">
          <section className="eng-card">
            <h3>{t("ENG_an_summary")}</h3>
            <p className="eng-row"><Badge tone="info">{asStr(i.intent) || "\u2014"}</Badge></p>
            <p className="eng-text" style={{ marginBlockStart: 8 }}>{asStr(i.summary) || "\u2014"}</p>
          </section>
          <section className="eng-card">
            <h3>{t("ENG_an_requirements")}</h3>
            {reqs.length === 0 ? <p className="eng-muted">{t("ENG_an_noItems")}</p> : (
              <ul className="eng-list">{reqs.map((r, k) => <li key={k}><Mono>{asStr(r.id)}</Mono> {asStr(r.text)} <Badge tone="neutral">{asStr(r.source) === "user" ? t("ENG_an_user") : t("ENG_an_inferred")}</Badge></li>)}</ul>
            )}
          </section>
          <section className="eng-card">
            <h3>{t("ENG_an_ambiguities")}</h3>
            <BulletList items={asList(i.ambiguities).map(asStr).filter(Boolean)} empty={t("ENG_an_noItems")} />
            <h4>{t("ENG_an_missing")}</h4>
            <BulletList items={asList(i.missing_information).map(asStr).filter(Boolean)} empty={t("ENG_an_noItems")} />
          </section>
          <section className="eng-card">
            <h3>{t("ENG_an_inspections")}</h3>
            {inspections.length === 0 ? <p className="eng-muted">{t("ENG_an_noItems")}</p> : (
              <ul className="eng-list">{inspections.map((r, k) => <li key={k}><Mono>{asStr(r.tool)}</Mono> {asStr(r.reason)}</li>)}</ul>
            )}
          </section>
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------------------------------------------ repository context
interface ContextDoc {
  revision?: Record<string, unknown> | null; evidence?: Record<string, unknown>[]; excerpts?: Record<string, unknown> | null;
  excerpts_withheld?: boolean; withheld?: unknown[]; invocations?: unknown[]; limits?: Record<string, unknown> | null;
}
export function ContextSection({ journey: j, refreshKey }: { journey: Journey; refreshKey: string }) {
  const { t } = useSession();
  const res = useGet<ContextDoc>(`/engineering/tasks/${j.task_id}/context`, refreshKey);
  return (
    <Fetched res={res} emptyText={t("ENG_cx_none")}>
      {(c) => {
        const ev = asList(c.evidence) as Record<string, unknown>[];
        const excerpts = c.excerpts ? Object.entries(c.excerpts) : [];
        return (
          <>
            <div className="eng-grid">
              <section className="eng-card">
                <h3>{t("ENG_cx_revision")}</h3>
                <dl className="au-kv">{evidenceRows(c.revision).map((r) => <Kv key={r.key} label={r.key}><Mono>{r.value}</Mono></Kv>)}</dl>
              </section>
              <section className="eng-card">
                <h3>{t("ENG_cx_limits")}</h3>
                <dl className="au-kv">{evidenceRows(c.limits).map((r) => <Kv key={r.key} label={r.key}><Mono>{r.value}</Mono></Kv>)}</dl>
                <p className="eng-muted" style={{ marginBlockStart: 8 }}>{t("ENG_cx_invocations")}: <Mono>{asList(c.invocations).length}</Mono> · {t("ENG_cx_withheld")}: <Mono>{asList(c.withheld).length}</Mono></p>
              </section>
            </div>
            <section className="eng-card">
              <h3>{t("ENG_cx_evidence")} <Mono>{ev.length}</Mono></h3>
              {ev.length === 0 ? <p className="eng-muted">{t("ENG_cx_noEvidence")}</p> : (
                <ul className="eng-list" style={{ listStyle: "none", paddingInlineStart: 0 }}>
                  {ev.slice(0, 100).map((e, k) => (
                    <li key={k}><Mono>{asStr(e.id) || String(k + 1)}</Mono> {evidenceRows(e).filter((r) => r.key !== "id").slice(0, 4).map((r) => <span key={r.key} className="eng-muted"> {r.key}=<Mono>{shortDigest(r.value, 80)}</Mono></span>)}</li>
                  ))}
                </ul>
              )}
            </section>
            <section className="eng-card">
              <h3>{t("ENG_cx_excerpts")}</h3>
              {c.excerpts_withheld ? <p className="eng-banner eng-banner--warn" role="note">{t("ENG_cx_excerptsWithheld")}</p>
                : excerpts.length === 0 ? <p className="eng-muted">{t("ENG_an_noItems")}</p>
                : excerpts.slice(0, 50).map(([k, v]) => (
                  <details key={k} style={{ marginBlockEnd: 8 }}><summary><span className="eng-path">{k}</span></summary><pre className="eng-pre">{typeof v === "string" ? v : JSON.stringify(v, null, 2)}</pre></details>))}
            </section>
          </>
        );
      }}
    </Fetched>
  );
}

// ------------------------------------------------------------------------------------------------ plan
interface PlanResp { version: number; status: string; plan_digest: string; objective?: string; source?: string; created_at?: string | null;
  validation?: { valid: boolean; issues: { code?: string; path?: string; message?: string; severity?: string }[] } | null; content_withheld?: boolean;
  verification?: { verdict?: string; verifier?: string } | null; [k: string]: unknown }
export function PlanSection({ journey: j, refreshKey }: { journey: Journey; refreshKey: string }) {
  const { t } = useSession();
  const v = j.plan?.version ?? null;
  const res = useGet<PlanResp>(v === null ? null : `/engineering/tasks/${j.task_id}/plans/${v}`, refreshKey);
  if (v === null) return <EmptyState icon="inbox" title={t("ENG_pl_none")} />;
  return (
    <Fetched res={res} emptyText={t("ENG_pl_none")}>
      {(p) => {
        const view = planView(p as Record<string, unknown>);
        const val = p.validation ?? j.plan?.validation ?? null;
        return (
          <>
            <section className="eng-card">
              <dl className="au-kv">
                <Kv label={t("ENG_pl_version")}><Mono>v{p.version}</Mono></Kv>
                <Kv label={t("ENG_pl_status")}><StatusTag status={p.status} /></Kv>
                <Kv label={t("ENG_pl_digest")}><Mono>{p.plan_digest}</Mono></Kv>
                {p.verification?.verdict && <Kv label={t("ENG_pl_verification")}><Badge tone={verdictTone(p.verification.verdict)}>{t(verdictKey(p.verification.verdict))}</Badge></Kv>}
              </dl>
              {p.content_withheld && <p className="eng-banner eng-banner--warn" role="note" style={{ marginBlockStart: 8 }}>{t("ENG_pl_withheld")}</p>}
            </section>
            {val && (
              <section className="eng-card" aria-labelledby="pl-val">
                <h3 id="pl-val">{t("ENG_pl_validation")}</h3>
                <p className="eng-row"><Badge tone={val.valid ? "success" : "error"}>{val.valid ? t("ENG_pl_valid") : t("ENG_pl_invalid")}</Badge></p>
                <h4>{t("ENG_pl_issues")}</h4>
                {val.issues.length === 0 ? <p className="eng-muted">{t("ENG_pl_noIssues")}</p> : (
                  <ul className="eng-list">{val.issues.map((is, k) => <li key={k}><Badge tone={severityTone(is.severity ?? "")}>{is.severity ?? "-"}</Badge> {is.message} {is.path && <Mono>{is.path}</Mono>} {is.code && <Mono>{is.code}</Mono>}</li>)}</ul>
                )}
              </section>
            )}
            {view && (
              <>
                {view.objective && <section className="eng-card"><h3>{t("ENG_pl_objective")}</h3><p className="eng-text">{view.objective}</p></section>}
                <section className="eng-card" aria-labelledby="pl-steps">
                  <h3 id="pl-steps">{t("ENG_pl_steps")} <Mono>{view.steps.length}</Mono></h3>
                  {view.steps.length === 0 ? <p className="eng-muted">{t("ENG_pl_noSteps")}</p> : (
                    <ol className="eng-steps">{view.steps.map((s) => (
                      <li key={s.id} className="eng-step">
                        <span className="eng-step-title"><Mono>{s.id}</Mono> {s.title}{s.risk && <Badge tone={severityTone(s.risk)}>{t("ENG_pl_risk")}: {s.risk}</Badge>}</span>
                        {s.description && <p className="eng-text">{s.description}</p>}
                        {s.expected && <p className="eng-muted"><strong>{t("ENG_pl_expected")}:</strong> {s.expected}</p>}
                        {s.dependsOn.length > 0 && <p className="eng-muted"><strong>{t("ENG_pl_dependsOn")}:</strong> {s.dependsOn.map((d) => <span key={d}><Mono>{d}</Mono> </span>)}</p>}
                        {s.verify.length > 0 && <><span className="eng-muted"><strong>{t("ENG_pl_verify")}:</strong></span><BulletList items={s.verify} /></>}
                      </li>))}
                    </ol>
                  )}
                </section>
                <div className="eng-grid">
                  <section className="eng-card"><h3>{t("ENG_pl_assumptions")}</h3><BulletList items={view.assumptions} empty={t("ENG_an_noItems")} /></section>
                  <section className="eng-card"><h3>{t("ENG_pl_risks")}</h3>
                    {view.risks.length === 0 ? <p className="eng-muted">{t("ENG_an_noItems")}</p> : <ul className="eng-list">{view.risks.map((r, k) => <li key={k}><Badge tone={severityTone(r.severity)}>{r.severity || "-"}</Badge> {r.description}{r.mitigation && <span className="eng-muted"> ({t("ENG_pl_mitigation")}: {r.mitigation})</span>}</li>)}</ul>}
                  </section>
                  <section className="eng-card"><h3>{t("ENG_pl_changes")}</h3>
                    {view.proposedChanges.length === 0 ? <p className="eng-muted">{t("ENG_an_noItems")}</p> : <ul className="eng-list">{view.proposedChanges.map((c, k) => <li key={k}>{c.description} {c.change && <Badge tone="neutral">{c.change}</Badge>} {c.paths.map((p2) => <span key={p2}><Mono>{p2}</Mono> </span>)}</li>)}</ul>}
                  </section>
                  <section className="eng-card"><h3>{t("ENG_pl_acceptance")}</h3>
                    {view.acceptance.length === 0 ? <p className="eng-muted">{t("ENG_an_noItems")}</p> : <ul className="eng-list">{view.acceptance.map((a) => <li key={a.id}><Mono>{a.id}</Mono> {a.text}</li>)}</ul>}
                  </section>
                  <section className="eng-card"><h3>{t("ENG_pl_recommendations")}</h3><BulletList items={view.recommendations} empty={t("ENG_an_noItems")} /></section>
                  <section className="eng-card"><h3>{t("ENG_pl_security")}</h3><BulletList items={view.security} empty={t("ENG_an_noItems")} /><h4>{t("ENG_pl_rollback")}</h4><BulletList items={view.rollback} empty={t("ENG_an_noItems")} /></section>
                </div>
              </>
            )}
          </>
        );
      }}
    </Fetched>
  );
}

// ------------------------------------------------------------------------------------------------ approvals
export function ApprovalsSection({ journey: j }: { journey: Journey }) {
  const { t } = useSession();
  const ap = j.plan?.approval ?? null;
  const er = j.execution_request;
  return (
    <div className="eng-grid">
      <section className="eng-card" aria-labelledby="ap-plan">
        <h3 id="ap-plan">{t("ENG_ap_title")}</h3>
        {ap ? (
          <dl className="au-kv">
            <Kv label={t("ENG_ap_status")}><StatusTag status={ap.status} /></Kv>
            <Kv label={t("ENG_ap_decidedBy")}>{ap.decided_by != null ? <UserRef id={ap.decided_by} /> : "\u2014"}</Kv>
            <Kv label={t("ENG_ap_decidedAt")}>{when(ap.decided_at)}</Kv>
            <Kv label="ID"><Mono>{ap.id}</Mono></Kv>
          </dl>
        ) : <p className="eng-muted">{t("ENG_ap_none")}</p>}
      </section>
      <section className="eng-card" aria-labelledby="ap-req">
        <h3 id="ap-req">{t("ENG_ap_request")}</h3>
        {er ? (
          <dl className="au-kv">
            <Kv label={t("ENG_ap_requestStatus")}><StatusTag status={er.status} /></Kv>
            <Kv label={t("ENG_ap_requestPlan")}><Mono>v{er.plan_version}</Mono></Kv>
            <Kv label="ID"><Mono>{String(er.artifact_id)}</Mono></Kv>
          </dl>
        ) : <p className="eng-muted">{t("ENG_ap_requestNone")}</p>}
      </section>
      <section className="eng-card" aria-labelledby="ap-rev">
        <h3 id="ap-rev">{t("ENG_ap_resultReview")}</h3>
        {j.review ? (
          <dl className="au-kv">
            <Kv label={t("ENG_ov_review")}><Badge tone={j.review.decision === "accepted" ? "success" : "error"}>{j.review.decision === "accepted" ? t("ENG_ov_accepted") : t("ENG_ov_rejectedR")}</Badge></Kv>
            <Kv label={t("ENG_ov_by")}>{j.review.by != null ? <UserRef id={j.review.by} /> : "\u2014"}</Kv>
            <Kv label={t("ENG_ap_decidedAt")}>{when(j.review.at)}</Kv>
            <Kv label={t("ENG_ov_comment")}>{j.review.comment || "\u2014"}</Kv>
          </dl>
        ) : <p className="eng-muted">{t("ENG_ov_noReview")}</p>}
      </section>
    </div>
  );
}

// ------------------------------------------------------------------------------------------------ execution
function ExecutionCard({ ex }: { ex: ExecutionObj }) {
  const { t } = useSession();
  const sk = `ENG_exs_${ex.status}`;
  const warnings = asList(ex.warnings).map(normalizeFinding).filter((w) => w.title);
  return (
    <section className="eng-card" aria-label={t("ENG_ex_current")}>
      <dl className="au-kv">
        <Kv label="ID"><Mono>{String(ex.execution_id)}</Mono></Kv>
        <Kv label={t("ENG_ex_status")}><StatusTag status={ex.status} />{t(sk) !== sk && <span className="eng-muted"> {t(sk)}</span>}</Kv>
        <Kv label={t("ENG_ex_stage")}><StageBadge stage={ex.stage} /></Kv>
        <Kv label={t("ENG_ex_agent")}>{ex.agent ? <Mono>{ex.agent.id} @ {ex.agent.version}</Mono> : "\u2014"}</Kv>
        <Kv label={t("ENG_ex_verifier")}>{ex.verifier ? <Mono>{ex.verifier.principal}</Mono> : "\u2014"}</Kv>
        <Kv label={t("ENG_ex_profile")}>{ex.profile ? <><Mono>{ex.profile.id}</Mono> <Mono title={ex.profile.image}>{ex.profile.image.length > 48 ? `${ex.profile.image.slice(0, 24)}…${ex.profile.image.slice(-12)}` : ex.profile.image}</Mono></> : "\u2014"}</Kv>
        <Kv label={t("ENG_ex_sandbox")}>{ex.sandbox ? <Mono>{ex.sandbox.runtime} · {t("ENG_ex_network")}={ex.sandbox.network} · cpu {String(ex.sandbox.cpus)} · mem {String(ex.sandbox.memory)} · pids {ex.sandbox.pids} · {ex.sandbox.timeout_seconds}s</Mono> : "\u2014"}</Kv>
        <Kv label={t("ENG_ex_started")}>{when(ex.started_at)}</Kv>
        <Kv label={t("ENG_ex_completed")}>{when(ex.completed_at)}</Kv>
        <Kv label={t("ENG_ex_elapsed")}>{ex.elapsed_seconds != null ? <Mono>{formatElapsed(ex.elapsed_seconds)}</Mono> : "\u2014"}</Kv>
        <Kv label={t("ENG_ex_model")}>{ex.model ? <Mono>{ex.model.provider} / {ex.model.model} · {ex.model.prompt_version}</Mono> : <span className="eng-muted">{t("ENG_ex_modelNone")}</span>}</Kv>
        {ex.usage && <Kv label={t("ENG_ex_usage")}><Mono>{t("ENG_ex_tokens")}={String(ex.usage.tokens)} · {t("ENG_ex_cost")}={String(ex.usage.cost)}</Mono></Kv>}
        <Kv label={t("ENG_ex_planVersion")}>{ex.plan_version != null ? <Mono>v{ex.plan_version}</Mono> : "\u2014"}</Kv>
        <Kv label={t("ENG_ex_planDigest")}>{ex.plan_digest ? <Mono>{ex.plan_digest}</Mono> : "\u2014"}</Kv>
        <Kv label={t("ENG_ex_base")}>{ex.base_commit ? <Mono>{ex.base_commit}</Mono> : "\u2014"}</Kv>
        <Kv label={t("ENG_ex_tree")}>{ex.result_tree ? <Mono>{ex.result_tree}</Mono> : "\u2014"}</Kv>
        {ex.error && <Kv label={t("ENG_ex_error")}><Mono>{ex.error}</Mono></Kv>}
      </dl>
      {ex.status === "cancelled" && <p className="eng-banner eng-banner--warn" role="note" style={{ marginBlockStart: 8 }}>{t("ENG_ex_cancelled")}</p>}
      {warnings.length > 0 && <><h4>{t("ENG_ex_warnings")}</h4><ul className="eng-list">{warnings.map((w, k) => <li key={k}>{w.title}</li>)}</ul></>}
    </section>
  );
}

export function ExecutionSection({ journey: j, refreshKey }: { journey: Journey; refreshKey: string }) {
  const { t } = useSession();
  const res = useGet<{ items: ExecutionObj[] }>(`/engineering/tasks/${j.task_id}/executions`, refreshKey);
  return (
    <div className="au-stack">
      <p className="eng-muted">{t("ENG_ex_noProgress")}</p>
      {j.execution && <ExecutionCard ex={j.execution} />}
      <Fetched res={res} emptyText={t("ENG_ex_none")}>
        {(d) => {
          const history = asList(d.items).filter((e) => String((e as ExecutionObj).execution_id) !== String(j.execution?.execution_id)) as ExecutionObj[];
          if (!j.execution && history.length === 0) return <EmptyState icon="inbox" title={t("ENG_ex_none")} />;
          if (history.length === 0) return null;
          return (
            <section aria-label={t("ENG_ex_history")} className="au-stack">
              <h3 className="eng-muted" style={{ margin: 0 }}>{t("ENG_ex_history")}</h3>
              {history.map((e) => <ExecutionCard key={String(e.execution_id)} ex={e} />)}
            </section>
          );
        }}
      </Fetched>
    </div>
  );
}

// ------------------------------------------------------------------------------------------------ code changes
export function ChangesSection({ journey: j, refreshKey }: { journey: Journey; refreshKey: string }) {
  const { t } = useSession();
  const eid = eidOf(j);
  const res = useGet<ChangesDoc>(eid === null ? null : `/engineering/executions/${eid}/changes`, refreshKey);
  if (eid === null) return <EmptyState icon="inbox" title={t("ENG_ch_none")} />;
  return (
    <Fetched res={res} emptyText={t("ENG_ch_none")}>
      {(c) => (
        <>
          <section className="eng-card">
            <dl className="au-kv">
              <Kv label={t("ENG_ch_base")}>{c.base_commit ? <Mono>{c.base_commit}</Mono> : "\u2014"}</Kv>
              <Kv label={t("ENG_ch_branch")}>{c.branch ? <Mono>{c.branch}</Mono> : "\u2014"}</Kv>
              <Kv label={t("ENG_ch_tree")}>{c.result_tree ? <Mono>{c.result_tree}</Mono> : "\u2014"}</Kv>
              <Kv label={t("ENG_ch_digest")}><Mono>{c.diff_sha256}</Mono></Kv>
            </dl>
          </section>
          <section className="eng-card" aria-labelledby="ch-files">
            <h3 id="ch-files">{t("ENG_ch_files")} <Mono>{c.files.length}</Mono></h3>
            {c.files.length === 0 ? <p className="eng-muted">{t("ENG_ch_none")}</p> : (
              <div className="au-table-wrap" role="region" tabIndex={0} aria-label={t("ENG_ch_files")}>
                <table className="eng-files">
                  <thead><tr><th scope="col">{t("ENG_ch_files")}</th><th scope="col">{t("status")}</th><th scope="col">{t("ENG_ch_additions")} / {t("ENG_ch_deletions")}</th><th scope="col">{t("ENG_ch_steps")}</th></tr></thead>
                  <tbody>{c.files.map((f) => (
                    <tr key={f.path}>
                      <td><span className="eng-path">{f.path}</span></td>
                      <td><Badge tone={changeTone(f.change)}>{t(changeKey(f.change))}</Badge></td>
                      <td><span className="eng-stat eng-stat--add">+{f.additions}</span> <span className="eng-stat eng-stat--del">-{f.deletions}</span></td>
                      <td>{f.plan_step_ids?.length ? f.plan_step_ids.map((s) => <span key={s}><Mono>{s}</Mono> </span>) : <span className="eng-muted">{t("ENG_ch_noSteps")}</span>}</td>
                    </tr>))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
          <DiffViewer diff={c.diff ?? ""} listed={c.files} />
        </>
      )}
    </Fetched>
  );
}

// ------------------------------------------------------------------------------------------------ build, tests, security
export function ChecksSection({ journey: j, refreshKey }: { journey: Journey; refreshKey: string }) {
  const { t } = useSession();
  const eid = eidOf(j);
  const res = useGet<Record<string, unknown>>(eid === null ? null : `/engineering/executions/${eid}/checks`, refreshKey);
  if (eid === null) return <EmptyState icon="inbox" title={t("ENG_ck_none")} />;
  return (
    <Fetched res={res} emptyText={t("ENG_ck_none")}>
      {(doc) => {
        const checks = normalizeChecks(doc);
        const sec = securityFindings(checks);
        const profile = doc.profile && typeof doc.profile === "object" ? asStr((doc.profile as Record<string, unknown>).id) : asStr(doc.profile);
        if (checks.length === 0) return <EmptyState icon="inbox" title={t("ENG_ck_none")} />;
        return (
          <>
            {profile && <p className="eng-muted">{t("ENG_ck_profile")}: <Mono>{profile}</Mono></p>}
            <div className="eng-grid">
              {checks.map((c) => (
                <section key={c.key} className="eng-card eng-check" aria-label={t(`ENG_ck_name_${c.key}`)}>
                  <div className="eng-check-head"><strong>{t(`ENG_ck_name_${c.key}`)}</strong><Badge tone={checkTone(c.status)}>{t(checkStatusKey(c.status))}</Badge></div>
                  {c.summary && <p className="eng-text">{c.summary}</p>}
                  {c.excerpt && <details><summary>{t("ENG_ck_excerpt")}</summary><pre className="eng-pre">{c.excerpt}</pre></details>}
                  {c.findings.length > 0 && (
                    <ul className="eng-list">{c.findings.slice(0, 50).map((f, k) => <li key={k}>{f.severity && <Badge tone={severityTone(f.severity)}>{f.severity}</Badge>} {f.title} {f.location && <Mono>{f.location}</Mono>}</li>)}</ul>
                  )}
                </section>
              ))}
            </div>
            <section className="eng-card" aria-labelledby="sec-f">
              <h3 id="sec-f">{t("ENG_sec_title")} <Mono>{sec.length}</Mono></h3>
              {sec.length === 0 ? <p className="eng-muted">{t("ENG_sec_none")}</p> : (
                <ul className="eng-list">{sec.map((f, k) => <li key={k} className="eng-finding">{f.severity && <Badge tone={severityTone(f.severity)}>{f.severity}</Badge>}<span>{f.title}</span>{f.location && <Mono>{f.location}</Mono>}<span className="eng-muted">{t("ENG_sec_source")}: {t(`ENG_ck_name_${f.source}`)}</span></li>)}</ul>
              )}
            </section>
          </>
        );
      }}
    </Fetched>
  );
}

// ------------------------------------------------------------------------------------------------ independent verification
interface VerificationDoc { verdict: string; verifier?: string; findings?: unknown[]; evidence?: unknown; verified_at?: string | null }
export function VerificationSection({ journey: j, refreshKey }: { journey: Journey; refreshKey: string }) {
  const { t } = useSession();
  const eid = eidOf(j);
  const res = useGet<VerificationDoc>(eid === null ? null : `/engineering/executions/${eid}/verification`, refreshKey);
  if (eid === null) return <EmptyState icon="inbox" title={t("ENG_vf_none")} />;
  return (
    <Fetched res={res} emptyText={t("ENG_vf_none")}>
      {(v) => {
        const findings = asList(v.findings).map(normalizeFinding).filter((f) => f.title || f.location);
        const rows = evidenceRows(v.evidence);
        return (
          <>
            <p className="eng-muted">{t("ENG_vf_independent")}</p>
            <section className="eng-card">
              <dl className="au-kv">
                <Kv label={t("ENG_vf_verdict")}><Badge tone={verdictTone(v.verdict)}>{t(verdictKey(v.verdict))}</Badge></Kv>
                <Kv label={t("ENG_vf_verifier")}>{v.verifier ? <Mono>{v.verifier}</Mono> : "\u2014"}</Kv>
                <Kv label={t("ENG_vf_at")}>{when(v.verified_at)}</Kv>
              </dl>
            </section>
            <div className="eng-grid">
              <section className="eng-card"><h3>{t("ENG_vf_findings")}</h3>
                {findings.length === 0 ? <p className="eng-muted">{t("ENG_vf_noFindings")}</p> : <ul className="eng-list">{findings.map((f, k) => <li key={k}>{f.severity && <Badge tone={severityTone(f.severity)}>{f.severity}</Badge>} {f.title} {f.location && <Mono>{f.location}</Mono>}</li>)}</ul>}
              </section>
              <section className="eng-card"><h3>{t("ENG_vf_evidence")}</h3>
                {rows.length === 0 ? <p className="eng-muted">{t("ENG_an_noItems")}</p> : <dl className="au-kv">{rows.map((r) => <Kv key={r.key} label={r.key}><Mono>{r.value}</Mono></Kv>)}</dl>}
              </section>
            </div>
          </>
        );
      }}
    </Fetched>
  );
}

// ------------------------------------------------------------------------------------------------ evidence and history
export function HistorySection({ events, error, loading, loaded, reload }: { events: TaskEvent[]; error: ApiProblemError | null; loading: boolean; loaded: boolean; reload: () => void }) {
  const { t } = useSession();
  if (!loaded && loading) return <LoadingState label={t("loading")} />;
  if (!loaded && error) return <ProblemAlert error={error} onRetry={reload} />;
  const groups = groupEventsByDay(events);
  return (
    <div className="au-stack">
      {error && <ProblemAlert error={error} onRetry={reload} />}
      <div className="eng-row">
        <span className="eng-muted" role="status">{t("ENG_hi_count", { n: events.length })}</span>
        <Button size="sm" onClick={reload} loading={loading} icon={<Icon name="refresh" size={14} />}>{t("refresh")}</Button>
      </div>
      {events.length === 0 ? <EmptyState icon="inbox" title={t("ENG_hi_empty")} /> : groups.map((g, gi) => (
        <TimelineGroup key={`${g.day}-${gi}`} id={`eng-day-${gi}`} title={g.day || "\u2014"} count={g.items.length}>
          {g.items.map((e) => {
            const facts = eventFacts(e);
            return (
              <TimelineItem key={e.seq} tone={eventTone(e)} time={e.occurred_at ? stamp(e.occurred_at).slice(11) : undefined}>
                <span className="eng-ev-title">{t(eventTitleKey(e.operation))}</span>{" "}
                <span className="eng-muted">{t("ENG_hi_seq")} <Ltr mono>{e.seq}</Ltr>{e.actor_kind ? <> · {t("ENG_hi_actor")}: {e.actor_kind === "user" || e.actor_user_id != null ? <>{t("ENG_hi_user")} <UserRef id={e.actor_user_id ?? null} /></> : t("ENG_hi_system")}</> : null}</span>
                {e.reason && <p className="eng-ev-reason">{t("ENG_hi_reason")}: {e.reason}</p>}
                {facts.length > 0 && (
                  <span className="eng-facts">{facts.map((f) => <span key={f.key}>{t(eventFactLabelKey(f.key))}: <code title={f.full}>{f.value}</code></span>)}</span>
                )}
              </TimelineItem>
            );
          })}
        </TimelineGroup>
      ))}
    </div>
  );
}
