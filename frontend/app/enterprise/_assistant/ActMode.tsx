"use client";
import Link from "next/link";
import { useCallback, useReducer, useRef, useState } from "react";
import type { FormEvent } from "react";
import { Banner } from "../../_design-system/components/Banner";
import { Button, buttonClass } from "../../_design-system/components/Button";
import { Input } from "../../_design-system/components/Field";
import { KeyValueList } from "../../_design-system/components/KeyValueList";
import { useToast } from "../../_design-system/components/Toast";
import { orgPath } from "../_lib/api-client";
import { selectableRepositories } from "../_lib/engineering-logic";
import type { RepositoryLite } from "../_lib/engineering-logic";
import { useSession } from "../_lib/session";
import { useAction } from "../_lib/use-action";
import { toProblem, useAsync } from "../_lib/use-async";
import type { useIdempotencyKey } from "../_lib/use-idem";
import { Gate, Problem, useFocusWhen, useKeepFocus } from "./common";
import type { RecordFn } from "./common";
import {
  ACT_IDLE, ACT_KINDS, GOAL_MAX, PRIORITIES, actReducer, availability, buildBatchRequest, buildEngineeringRequest, buildTaskRequest, classifyProblem, problemOutcome,
} from "./logic";
import type { ActKind } from "./logic";

export function ActMode({ active, record, idem, onNavigate }: {
  active: boolean; record: RecordFn; idem: ReturnType<typeof useIdempotencyKey>; onNavigate: () => void;
}) {
  const { t, client, orgId, can, permStatus } = useSession();
  const toast = useToast();
  const [kind, setKind] = useState<ActKind>("task");
  const access = availability(kind, permStatus, can);
  const [state, dispatch] = useReducer(actReducer, ACT_IDLE);
  const act = useAction();
  const inFlight = useRef(false);
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [priority, setPriority] = useState<string>("medium");
  const [repo, setRepo] = useState("");
  const [goal, setGoal] = useState("");
  const root = useKeepFocus(active);
  const review = useRef<HTMLElement>(null);
  const done = useRef<HTMLElement>(null);
  useFocusWhen(review, state.step === "review");
  useFocusWhen(done, state.step === "done");

  const needRepos = active && kind === "engineering" && access.state === "ok" && orgId !== null;
  const loadRepos = useCallback(() => client.get<{ items: RepositoryLite[] }>(orgPath(orgId as number, "/engineering/repositories")), [client, orgId]);
  const repos = useAsync(loadRepos, needRepos);
  const options = selectableRepositories(repos.data?.items ?? []);

  const request = orgId === null || access.state !== "ok" ? null
    : kind === "task" ? buildTaskRequest(orgId, { title, description, priority })
    : kind === "engineering" ? buildEngineeringRequest(orgId, { repositoryId: repo, title, text: description })
    : buildBatchRequest(orgId, goal);
  const label = kind === "batch" ? goal : title;

  function choose(k: ActKind) { setKind(k); dispatch({ type: "edit" }); act.clear(); }

  function toReview(e: FormEvent) { e.preventDefault(); act.clear(); dispatch({ type: "review", request }); }

  /** Sends exactly the reviewed snapshot, once per click. Only creation endpoints: no approval or execution call exists here. */
  async function send() {
    if (inFlight.current || state.step !== "review") return;
    const r = state.request;
    inFlight.current = true;
    dispatch({ type: "send" });
    await act.run(async () => {
      try {
        const res = await client.post<unknown>(r.path, { body: r.body, idempotencyKey: r.idempotent ? idem.keyFor({ path: r.path, body: r.body }) : undefined });
        idem.reset();
        dispatch({ type: "succeeded", response: res });
        record(label, "submitted");
        toast.push("success", t(`AST_done_${r.kind}`));
        setTitle(""); setDescription(""); setGoal(""); setRepo(""); setPriority("medium");
      } catch (e) {
        const p = toProblem(e);
        const k = classifyProblem(p.status, p.code);
        dispatch({ type: "failed", kind: k });
        record(label, problemOutcome(k));
        throw e;
      }
    });
    inFlight.current = false;
  }

  const reviewed = state.step === "review" || state.step === "sending" ? state.request : null;
  const outcome = state.step === "done" ? state.outcome : null;

  return (
    <div className="ast-mode" ref={root} tabIndex={-1}>
      <p className="au-note">{t("AST_act_intro")}</p>
      <div className="au-field">
        <label htmlFor="ast-kind">{t("AST_act_kind")}</label>
        <select id="ast-kind" className="au-select au-select--field" value={kind} disabled={state.step === "sending"} onChange={(e) => choose(e.target.value as ActKind)}>
          {ACT_KINDS.map((k) => <option key={k} value={k}>{t(`AST_kind_${k}`)}</option>)}
        </select>
        <span className="au-field-hint">{t(`AST_kindHint_${kind}`)}</span>
      </div>
      <Gate a={access} />
      {state.step === "edit" && state.checkBeforeRetry && <Banner tone="warning" live>{t("AST_checkBeforeRetry")}</Banner>}
      {access.state === "ok" && state.step === "edit" && (
        <form className="au-stack" onSubmit={toReview} noValidate>
          {kind === "engineering" && (
            <>
              <div className="au-field">
                <label htmlFor="ast-repo">{t("ENG_repo")}</label>
                <select id="ast-repo" className="au-select au-select--field" value={repo} onChange={(e) => setRepo(e.target.value)}>
                  <option value="">{t("ENG_repoPh")}</option>
                  {options.map((r) => <option key={r.id} value={String(r.id)}>{r.name}</option>)}
                </select>
                {repos.status === "loading" && !repos.data && <span className="au-field-hint" role="status">{t("loading")}</span>}
                {repos.data && options.length === 0 && <span className="au-field-hint">{t("ENG_repoNone")}</span>}
              </div>
              <Problem error={repos.error} />
            </>
          )}
          {kind === "batch" ? (
            <div className="au-field">
              <label htmlFor="ast-bgoal">{t("AST_goal")}</label>
              <textarea id="ast-bgoal" className="au-textarea" dir="auto" value={goal} maxLength={GOAL_MAX} onChange={(e) => setGoal(e.target.value)} />
              <span className="au-field-hint">{t("AST_goalHint")}</span>
            </div>
          ) : (
            <>
              <Input label={t("AST_title")} dir="auto" value={title} maxLength={240} required onChange={(e) => setTitle(e.target.value)} />
              <div className="au-field">
                <label htmlFor="ast-desc">{t(kind === "engineering" ? "ENG_reqText" : "AST_description")}</label>
                <textarea id="ast-desc" className="au-textarea" dir="auto" value={description} maxLength={kind === "engineering" ? 8000 : 10000} onChange={(e) => setDescription(e.target.value)} />
                {kind === "engineering" && <span className="au-field-hint">{t("ENG_reqTextHint")}</span>}
              </div>
              {kind === "task" && (
                <div className="au-field">
                  <label htmlFor="ast-prio">{t("priority")}</label>
                  <select id="ast-prio" className="au-select au-select--field" value={priority} onChange={(e) => setPriority(e.target.value)}>
                    {PRIORITIES.map((p) => <option key={p} value={p}>{t(`pr_${p}`)}</option>)}
                  </select>
                </div>
              )}
            </>
          )}
          <div><Button variant="primary" type="submit" disabled={!request}>{t("AST_review")}</Button></div>
        </form>
      )}
      <Problem error={act.error} />
      {reviewed && (
        <section className="ast-card" ref={review} tabIndex={-1} aria-labelledby="ast-act-review">
          <h3 id="ast-act-review">{t("AST_reviewTitle")}</h3>
          <Banner tone="warning">{t(`AST_confirmNote_${reviewed.kind}`)}</Banner>
          <KeyValueList emptyLabel="-" items={Object.entries(reviewed.body).map(([k, v]) => ({
            id: k, label: t(`AST_field_${k}`),
            value: k === "repository_id" ? <bdi>{options.find((r) => r.id === v)?.name ?? String(v)}</bdi>
              : k === "priority" ? t(`pr_${String(v)}`)
              : v === "" ? null : <span className="ast-value" dir="auto">{String(v)}</span>,
          }))} />
          <div className="ast-actions">
            <Button variant="primary" loading={state.step === "sending"} onClick={() => void send()}>{t(`AST_confirm_${reviewed.kind}`)}</Button>
            <Button disabled={state.step === "sending"} onClick={() => { dispatch({ type: "edit" }); act.clear(); }}>{t("AST_back")}</Button>
          </div>
        </section>
      )}
      <div aria-live="polite">
        {outcome && (
          <section className="ast-card" ref={done} tabIndex={-1} aria-labelledby="ast-act-done">
            <h3 id="ast-act-done">{t(`AST_done_${outcome.kind}`)}</h3>
            <p>{t(`AST_doneBody_${outcome.kind}`, { n: outcome.count, id: outcome.taskId ?? "-" })}</p>
            {outcome.kind === "batch" && outcome.source === "local_fallback" && (
              <Banner tone="warning" title={t("AST_fallback")}>{t("AST_fallbackReason")} <code dir="ltr">{outcome.fallbackReason ?? "-"}</code></Banner>
            )}
            <div className="ast-actions">
              <Link className={buttonClass("primary")} href={outcome.href} onClick={onNavigate}>{t(outcome.kind === "engineering" ? "AST_openRequest" : "AST_openApprovals")}</Link>
              <Button onClick={() => dispatch({ type: "edit" })}>{t("AST_another")}</Button>
            </div>
          </section>
        )}
      </div>
    </div>
  );
}
