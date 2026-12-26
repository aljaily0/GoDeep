"use client";
import { useReducer, useRef, useState } from "react";
import type { FormEvent } from "react";
import { Banner } from "../../_design-system/components/Banner";
import { Button } from "../../_design-system/components/Button";
import { KeyValueList } from "../../_design-system/components/KeyValueList";
import {
  ANSWER_MAX_QUERY, POLICY_CATEGORIES, confirmBody, confirmSecondsLeft, confirmationUsable, findingText, queryBody,
} from "../_lib/ai-governance-logic";
import type { PreparedQuery, QueryResult } from "../_lib/ai-governance-logic";
import { orgPath } from "../_lib/api-client";
import { useSession } from "../_lib/session";
import { useAction } from "../_lib/use-action";
import { useNow } from "../_lib/use-now";
import { toProblem } from "../_lib/use-async";
import { Gate, Problem, useFocusWhen, useKeepFocus } from "./common";
import type { RecordFn } from "./common";
import { ASK_IDLE, askReducer, availability, canPrepare, classifyProblem, problemOutcome } from "./logic";

export function AskMode({ active, record }: { active: boolean; record: RecordFn }) {
  const { t, client, orgId, can, permStatus } = useSession();
  const access = availability("ask", permStatus, can);
  const act = useAction();
  const [category, setCategory] = useState("");
  const [query, setQuery] = useState("");
  const [state, dispatch] = useReducer(askReducer, ASK_IDLE);
  const inFlight = useRef(false);
  const root = useKeepFocus(active);
  const review = useRef<HTMLElement>(null);
  const answer = useRef<HTMLElement>(null);
  useFocusWhen(review, state.step === "prepared");
  useFocusWhen(answer, state.step === "answered");
  const now = useNow(1000).getTime();
  const draft = { category, query };
  const busy = state.step === "preparing" || state.step === "sending";
  const prep = state.step === "prepared" ? state.prep : null;
  const usable = state.step === "prepared" && confirmationUsable(state.prep, state.draft, draft, now);
  const blocked = state.blocked !== null && !canPrepare(state, draft) && !busy;

  function edit(c: string, q: string) { setCategory(c); setQuery(q); dispatch({ type: "edit" }); act.clear(); }

  /** One call of one step. Failures are reported as they are; nothing is retried. */
  async function step<T>(path: string, body: unknown, done: (r: T) => void) {
    inFlight.current = true;
    await act.run(async () => {
      try { done(await client.post<T>(path, { body })); }
      catch (e) {
        const p = toProblem(e);
        dispatch({ type: "failed", code: p.code });
        record(query, problemOutcome(classifyProblem(p.status, p.code)));
        throw e;
      }
    });
    inFlight.current = false;
  }

  function prepare(e: FormEvent) {
    e.preventDefault();
    if (inFlight.current || orgId === null || access.state !== "ok" || !canPrepare(state, draft)) return;
    dispatch({ type: "prepare", draft });
    void step<PreparedQuery>(orgPath(orgId, "/knowledge/public-query/prepare"), queryBody(category, query), (r) => dispatch({ type: "prepared", prep: r }));
  }

  function confirm() {
    if (inFlight.current || orgId === null || !prep || !usable) return;
    dispatch({ type: "send" });
    void step<QueryResult>(orgPath(orgId, "/knowledge/public-query/confirm"), confirmBody(prep), (r) => {
      dispatch({ type: "answered", result: r }); record(query, "answered");
    });
  }

  const result = state.step === "answered" ? state.result : null;
  return (
    <div className="ast-mode" ref={root} tabIndex={-1}>
      <p className="au-note">{t("AST_ask_intro")}</p>
      <Gate a={access} />
      {access.state === "ok" && (
        <form className="au-stack" onSubmit={prepare} noValidate>
          <div className="au-field">
            <label htmlFor="ast-cat">{t("AIG_tst_category")}</label>
            <select id="ast-cat" className="au-select au-select--field" value={category} disabled={busy} onChange={(e) => edit(e.target.value, query)}>
              <option value="">{t("AIG_tst_pickCategory")}</option>
              {POLICY_CATEGORIES.map((c) => <option key={c} value={c}>{t(`AIG_cat_${c}`)}</option>)}
            </select>
          </div>
          <div className="au-field">
            <label htmlFor="ast-q">{t("AST_ask_query")}</label>
            <textarea id="ast-q" className="au-textarea" dir="auto" value={query} readOnly={busy} maxLength={ANSWER_MAX_QUERY} onChange={(e) => edit(category, e.target.value)} aria-describedby="ast-q-h" />
            <span id="ast-q-h" className="au-field-hint">{t("AIG_tst_queryHint")}</span>
          </div>
          {blocked && <p className="au-note" role="status">{t("AST_ask_blocked")}</p>}
          <div><Button variant="primary" type="submit" loading={state.step === "preparing"} disabled={!canPrepare(state, draft)}>{t("AST_ask_prepare")}</Button></div>
        </form>
      )}
      <Problem error={act.error} />
      <div aria-live="polite">{busy && <p className="au-note">{t("AST_working")}</p>}{prep && <p className="au-sr-only">{t("AST_ask_reviewReady")}</p>}</div>
      {prep && (
        <section className="ast-card" ref={review} tabIndex={-1} aria-labelledby="ast-ask-review">
          <h3 id="ast-ask-review">{t("AIG_tst_confirmTitle")}</h3>
          <Banner tone={prep.leaves_local_environment ? "warning" : "info"}>{prep.leaves_local_environment ? t("AIG_tst_leavesNote") : t("AIG_tst_localNote")}</Banner>
          <KeyValueList emptyLabel="-" items={[
            { id: "q", label: t("AIG_tst_outbound"), value: <pre className="ast-pre" dir="auto">{prep.outbound_query}</pre> },
            { id: "d", label: t("AIG_tst_destination"), value: <bdi dir="ltr">{prep.destination.provider} / {prep.destination.model}{prep.destination.host ? ` (${prep.destination.host})` : ""}</bdi> },
            { id: "l", label: t("AIG_tst_destLocation"), value: t(`AIG_loc_${prep.destination.location === "local" ? "local" : "external"}`) },
            { id: "c", label: t("AIG_tst_category"), value: prep.category ? t(`AIG_cat_${prep.category}`) : null },
          ]} />
          {prep.notice && <p className="au-note" dir="auto">{prep.notice}</p>}
          <p className="au-note">{usable ? t("AIG_tst_expiresIn", { n: confirmSecondsLeft(prep, now) ?? 0 }) : t("AIG_tst_expired")}</p>
          <div className="ast-actions">
            <Button variant="primary" disabled={!usable} onClick={confirm}>{t("AIG_tst_confirmSend")}</Button>
            <Button onClick={() => dispatch({ type: "edit" })}>{t("AIG_tst_cancelPrepared")}</Button>
          </div>
        </section>
      )}
      <div aria-live="polite">
        {result && (
          <section className="ast-card" ref={answer} tabIndex={-1} aria-labelledby="ast-ask-answer">
            <h3 id="ast-ask-answer">{t("AIG_tst_answer")}</h3>
            <Banner tone="warning" title={t("AIG_tst_untrusted")}>{t("AIG_tst_untrustedNote")}</Banner>
            {result.answer ? <pre className="ast-pre" dir="auto">{result.answer}</pre> : <p className="au-note">{t("AIG_tst_noAnswer")}</p>}
            <KeyValueList emptyLabel="-" items={[
              { id: "d", label: t("AIG_tst_decision"), value: <bdi dir="ltr">{result.decision}</bdi> },
              { id: "p", label: t("AIG_tst_provider"), value: result.provider ? <bdi dir="ltr">{result.provider}</bdi> : null },
              { id: "m", label: t("AIG_tst_model"), value: result.model ? <bdi dir="ltr">{result.model}</bdi> : null },
              { id: "f", label: t("AIG_tst_findings"), value: result.findings?.length ? <bdi>{result.findings.map(findingText).join(", ")}</bdi> : t("AIG_tst_noFindings") },
            ]} />
          </section>
        )}
      </div>
    </div>
  );
}
