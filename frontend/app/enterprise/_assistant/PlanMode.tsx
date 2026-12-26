"use client";
import { useRef, useState } from "react";
import type { FormEvent } from "react";
import { Badge } from "../../_design-system/components/Badge";
import { Banner } from "../../_design-system/components/Banner";
import { Button } from "../../_design-system/components/Button";
import { useSession } from "../_lib/session";
import { useAction } from "../_lib/use-action";
import { toProblem } from "../_lib/use-async";
import { Gate, Problem, useFocusWhen, useKeepFocus } from "./common";
import type { RecordFn } from "./common";
import { GOAL_MAX, availability, classifyProblem, mapPlanPreview, planPreviewRequest, problemOutcome, validGoal } from "./logic";
import type { PlanPreviewResponse, PlanView } from "./logic";

export function PlanMode({ active, record }: { active: boolean; record: RecordFn }) {
  const { t, client, orgId, can, permStatus } = useSession();
  const access = availability("plan", permStatus, can);
  const act = useAction();
  const [goal, setGoal] = useState("");
  const [plan, setPlan] = useState<PlanView | null>(null);
  const inFlight = useRef(false);
  const root = useKeepFocus(active);
  const out = useRef<HTMLElement>(null);
  useFocusWhen(out, plan !== null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (inFlight.current || orgId === null || access.state !== "ok" || !validGoal(goal)) return;
    inFlight.current = true; setPlan(null);
    const req = planPreviewRequest(orgId, goal);
    await act.run(async () => {
      try {
        setPlan(mapPlanPreview(await client.post<PlanPreviewResponse>(req.path, { body: req.body })));
        record(goal, "proposal");
      } catch (err) {
        const p = toProblem(err);
        record(goal, problemOutcome(classifyProblem(p.status, p.code)));
        throw err;
      }
    });
    inFlight.current = false;
  }

  return (
    <div className="ast-mode" ref={root} tabIndex={-1}>
      <p className="au-note">{t("AST_plan_intro")}</p>
      <Gate a={access} />
      {access.state === "ok" && (
        <form className="au-stack" onSubmit={(e) => void submit(e)} noValidate>
          <div className="au-field">
            <label htmlFor="ast-goal">{t("AST_goal")}</label>
            <textarea id="ast-goal" className="au-textarea" dir="auto" value={goal} readOnly={act.busy} maxLength={GOAL_MAX}
              onChange={(e) => { setGoal(e.target.value); act.clear(); }} aria-describedby="ast-goal-h" />
            <span id="ast-goal-h" className="au-field-hint">{t("AST_goalHint")}</span>
          </div>
          <div><Button variant="primary" type="submit" loading={act.busy} disabled={!validGoal(goal)}>{t("AST_plan_submit")}</Button></div>
        </form>
      )}
      <Problem error={act.error} />
      <div aria-live="polite">
        {act.busy && <p className="au-note">{t("AST_working")}</p>}
        {plan && (
          <section className="ast-card" ref={out} tabIndex={-1} aria-labelledby="ast-plan-h">
            <h3 id="ast-plan-h">{t("AST_plan_title")}</h3>
            <Banner tone="info" title={t("AST_plan_proposal")}>{t("AST_plan_proposalBody", { tasks: plan.tasksCreated ?? "-", actions: plan.actionsExecuted ?? "-" })}</Banner>
            {!plan.modelUsed && <Banner tone="warning" title={t("AST_fallback")}>{t("AST_fallbackReason")} <code dir="ltr">{plan.fallbackReason ?? "-"}</code></Banner>}
            <p className="au-note" dir="auto">{plan.goal}</p>
            <ol className="ast-plan">{plan.tasks.map((x, i) => (
              <li key={i}>
                <div className="ast-plan-head"><strong dir="auto">{x.title}</strong><Badge tone={x.priority === "urgent" ? "error" : x.priority === "high" ? "warning" : "neutral"}>{t(`pr_${x.priority}`)}</Badge></div>
                {x.description && <p dir="auto">{x.description}</p>}
              </li>))}</ol>
            <p className="au-note">{t("AST_source")}: <bdi dir="ltr">{plan.source}</bdi>{plan.requestId && <> · <bdi dir="ltr">{plan.requestId}</bdi></>}</p>
          </section>
        )}
      </div>
    </div>
  );
}
