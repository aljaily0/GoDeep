"use client";
import { ProgressSteps } from "../../_design-system/components/ProgressSteps";
import { formatDate } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import { STEP_STATE_KEYS } from "./model";
import type { JourneyStep, StepState } from "./model";

/** The journey's steps, with the recorded time under each step that has one. */
export function JourneySteps({ steps, label, orientation = "horizontal" }: { steps: JourneyStep[]; label: string; orientation?: "horizontal" | "vertical" }) {
  const { t, lang } = useSession();
  const stateLabels = Object.fromEntries(Object.entries(STEP_STATE_KEYS).map(([k, v]) => [k, t(v)])) as Record<StepState, string>;
  return (
    <ProgressSteps label={label} orientation={orientation} stateLabels={stateLabels}
      steps={steps.map((s) => ({
        id: s.id, label: t(s.labelKey), state: s.state,
        description: s.at ? formatDate(lang, s.at) : s.descriptionKey ? t(s.descriptionKey) : undefined,
      }))} />
  );
}
