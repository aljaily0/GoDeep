"use client";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useState } from "react";
import { buttonClass, Button } from "../../../_design-system/components/Button";
import { Icon } from "../../../_design-system/components/Icon";
import { ErrorState, LoadingState, UnavailableState, EmptyState } from "../../../_design-system/components/States";
import { TabPanel, Tabs, useTabsId } from "../../../_design-system/components/Tabs";
import { classifyProblem, isTerminalStage, phaseSteps, stageEvidenceTab, stageHintKey } from "../../_lib/engineering-logic";
import type { Journey } from "../../_lib/engineering-logic";
import { Ltr } from "../../_lib/centre-ui";
import { useSession } from "../../_lib/session";
import { formatDate } from "../../_lib/i18n";
import { PageHeader, ProblemAlert, RequirePermission } from "../../_lib/ui";
import { ActionBar } from "../_components/ActionBar";
import { StageRail } from "../_components/StageRail";
import {
  AnalysisSection, ApprovalsSection, ChangesSection, ChecksSection, ContextSection, ExecutionSection, HistorySection, OverviewSection, PlanSection,
  VerificationSection,
} from "../_components/sections";
import { useEvents, useJourney } from "../_components/use-journey";
import { JourneySteps } from "../../_journey/JourneySteps";
import { StagePill } from "../../_journey/pills";
import "../../_journey/journey.css";
import "../engineering.css";

const TABS = ["overview", "analysis", "context", "plan", "approvals", "execution", "changes", "checks", "verification", "history"] as const;
type Tab = (typeof TABS)[number];

function LiveIndicator({ polling, visible, stale, age, interval, terminal, lastOk, onRetry, failed }: {
  polling: boolean; visible: boolean; stale: boolean; age: number; interval: number; terminal: boolean; lastOk: number | null; onRetry: () => void; failed: boolean;
}) {
  const { t, lang } = useSession();
  const msg = terminal ? t("ENG_pollingDone") : !visible ? t("ENG_pollingHidden") : polling ? t("ENG_polling", { n: interval }) : "";
  return (
    <div className="au-stack">
      <span className={`eng-live${stale ? " eng-live--stale" : ""}`} role="status" aria-live="polite">
        <Icon name={terminal ? "check" : "refresh"} size={14} />
        {msg}
        {lastOk !== null && <> · {t("ENG_updated", { t: formatDate(lang, new Date(lastOk).toISOString()) })}</>}
      </span>
      {(stale || failed) && (
        <div className="eng-banner eng-banner--warn" role="alert">
          <Icon name="alert" size={16} />
          <span>{failed ? t("ENG_refreshFailed") : t("ENG_stale", { n: age })}</span>
          <Button size="sm" onClick={onRetry}>{t("retry")}</Button>
        </div>
      )}
    </div>
  );
}

function JourneyView({ taskId }: { taskId: number }) {
  const { t, lang } = useSession();
  const jr = useJourney(taskId);
  const [tab, setTab] = useState<Tab>("overview");
  const idBase = useTabsId();
  const j: Journey | null = jr.journey;
  const events = useEvents(taskId, tab === "history" && j !== null, jr.lastOk);
  const back = <Link href="/enterprise/engineering" className={buttonClass("secondary", "md")}><Icon name="list" size={16} />{t("ENG_back")}</Link>;

  if (j === null) {
    if (jr.error) {
      const c = classifyProblem(jr.error.status, jr.error.code);
      return (
        <div className="eng-page">
          <PageHeader title={t("ENG_title")}>{back}</PageHeader>
          {jr.error.status === 404 ? <EmptyState icon="inbox" title={t("ENG_notFoundTitle")}>{t("ENG_notFoundBody")}</EmptyState>
            : c === "unavailable" ? <UnavailableState title={t("ENG_unavailableTitle")}>{t("ENG_unavailableBody")}</UnavailableState>
            : <ErrorState title={jr.error.title} meta={[jr.error.correlationId ? `${t("correlationId")}: ${jr.error.correlationId}` : "", jr.error.code ? `${t("errorCode")}: ${jr.error.code}` : ""].filter(Boolean)}
              onRetry={() => void jr.refresh()} retryLabel={t("retry")}>{jr.error.detail}</ErrorState>}
        </div>
      );
    }
    return <div className="eng-page"><PageHeader title={t("ENG_title")}>{back}</PageHeader><LoadingState label={t("loading")} /></div>;
  }

  const terminal = isTerminalStage(j.stage);
  const refreshKey = `${j.stage}|${j.plan?.version ?? ""}|${j.execution?.execution_id ?? j.latest_execution_id ?? ""}|${j.execution?.status ?? ""}`;
  const tabs = TABS.map((id) => ({ id, label: t(`ENG_tab_${id}`) }));
  const evidence = stageEvidenceTab(j.stage);
  const showEvidence = () => {
    if (!evidence) return;
    setTab(evidence);
    document.getElementById("jr-evidence")?.scrollIntoView({ block: "start" });
  };

  return (
    <div className="eng-page">
      <PageHeader title={j.title}>
        {back}
        <Button onClick={() => void jr.refresh()} loading={jr.loading} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
      </PageHeader>

      <JourneySteps label={t("JR_eng_phases")} steps={phaseSteps(j.stages ?? [])} />

      <div className="jr-workspace">
        <aside className="jr-side" aria-label={t("ENG_railLabel")}><StageRail journey={j} /></aside>
        <div className="jr-main">
          <section className="eng-head jr-current" aria-labelledby="jr-current-title">
            <h2 id="jr-current-title">{t("JR_eng_current")}</h2>
            <div className="eng-head-top">
              <StagePill stage={j.stage} />
              <span className="eng-head-hint" aria-live="polite">{t(stageHintKey(j.stage))}</span>
            </div>
            <div className="eng-head-meta">
              <span>ID <Ltr mono>#{j.task_id}</Ltr></span>
              {j.repository && <span>{t("ENG_ov_repo")}: {j.repository.name}</span>}
              {j.plan && <span>{t("ENG_ov_plan")}: <Ltr mono>v{j.plan.version}</Ltr></span>}
            </div>
            <LiveIndicator polling={jr.polling} visible={jr.visible} stale={jr.stale} age={jr.ageSeconds} interval={jr.intervalS} terminal={terminal} lastOk={jr.lastOk}
              failed={jr.error !== null} onRetry={() => void jr.refresh()} />
            {jr.error && <ProblemAlert error={jr.error} onRetry={() => void jr.refresh()} />}
            {evidence && <div><Button size="sm" onClick={showEvidence}>{t("JR_eng_openEvidence")}</Button></div>}
          </section>
          <ActionBar journey={j} onDone={() => void jr.refresh()} />

          <section id="jr-evidence" className="jr-main" aria-label={t("JR_eng_evidence")}>
      <Tabs tabs={tabs} value={tab} onChange={(id) => setTab(id as Tab)} label={t("ENG_tabsLabel")} dir={lang === "ar" ? "rtl" : "ltr"} idBase={idBase} />
      <TabPanel idBase={idBase} id="overview" active={tab === "overview"}><OverviewSection journey={j} /></TabPanel>
      <TabPanel idBase={idBase} id="analysis" active={tab === "analysis"}><AnalysisSection journey={j} /></TabPanel>
      <TabPanel idBase={idBase} id="context" active={tab === "context"}><ContextSection journey={j} refreshKey={refreshKey} /></TabPanel>
      <TabPanel idBase={idBase} id="plan" active={tab === "plan"}><PlanSection journey={j} refreshKey={refreshKey} /></TabPanel>
      <TabPanel idBase={idBase} id="approvals" active={tab === "approvals"}><ApprovalsSection journey={j} /></TabPanel>
      <TabPanel idBase={idBase} id="execution" active={tab === "execution"}><ExecutionSection journey={j} refreshKey={refreshKey} /></TabPanel>
      <TabPanel idBase={idBase} id="changes" active={tab === "changes"}><ChangesSection journey={j} refreshKey={refreshKey} /></TabPanel>
      <TabPanel idBase={idBase} id="checks" active={tab === "checks"}><ChecksSection journey={j} refreshKey={refreshKey} /></TabPanel>
      <TabPanel idBase={idBase} id="verification" active={tab === "verification"}><VerificationSection journey={j} refreshKey={refreshKey} /></TabPanel>
      <TabPanel idBase={idBase} id="history" active={tab === "history"}>
        <HistorySection events={events.events} error={events.error} loading={events.loading} loaded={events.loaded} reload={() => void events.reload()} />
      </TabPanel>
          </section>
        </div>
      </div>
    </div>
  );
}

export default function EngineeringTaskPage() {
  const params = useParams<{ taskId: string }>();
  const raw = Array.isArray(params?.taskId) ? params.taskId[0] : params?.taskId;
  const id = raw && /^\d+$/.test(raw) ? Number(raw) : null;
  const { t } = useSession();
  return (
    <RequirePermission permission="tasks.read">
      {id === null ? <EmptyState icon="inbox" title={t("ENG_notFoundTitle")}>{t("ENG_notFoundBody")}</EmptyState> : <JourneyView key={id} taskId={id} />}
    </RequirePermission>
  );
}
