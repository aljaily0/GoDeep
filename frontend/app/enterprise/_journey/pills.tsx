"use client";
import { StatusPill } from "../../_design-system/components/StatusPill";
import { approvalTone } from "../_lib/approvals-logic";
import type { ApprovalState } from "../_lib/approvals-logic";
import { stageLabelKey, stageMeta } from "../_lib/engineering-logic";
import { useSession } from "../_lib/session";
import { journeyStateKey, taskStatusTone } from "../_lib/tasks-logic";

/** Lifecycle status of a task; the precise journey_state is added when it says more than the status. */
export function TaskStatusPill({ status, journeyState }: { status: string; journeyState?: string | null }) {
  const { t } = useSession();
  const k = `st_${status}`, label = t(k);
  const detail = journeyStateKey(status, journeyState);
  return (
    <span className="jr-pills">
      <StatusPill tone={taskStatusTone(status)} label={label === k ? status : label} />
      {detail && <span className="jr-substate">{t(detail)}</span>}
    </span>
  );
}

export function ApprovalPill({ state }: { state: ApprovalState }) {
  const { t } = useSession();
  return <StatusPill tone={approvalTone(state)} label={t(`ap_state_${state}`)} />;
}

export function StagePill({ stage }: { stage: string }) {
  const { t } = useSession();
  return <StatusPill tone={stageMeta(stage).tone} label={t(stageLabelKey(stage))} />;
}
