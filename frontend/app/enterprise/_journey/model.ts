/**
 * The journey model shared by tasks, approvals and engineering (pure). A journey is a short list of steps with a state that
 * comes from real API fields, plus a list of recorded entries. Nothing is invented: an unknown position shows no progress.
 */
import type { StepState } from "../../_design-system/components/ui-logic";
import type { Tone } from "../../_design-system/components/Badge";

export type { StepState };
export interface JourneyStep { id: string; labelKey: string; state: StepState; at: string | null; descriptionKey?: string }
export interface JourneyFact { labelKey: string; value: string }
export interface JourneyEntry {
  id: string; at: string | null; titleKey: string; tone: Exclude<Tone, "accent">;
  by: number | null; byKind: string | null; reason: string; facts: JourneyFact[];
}
/** i18n key of each step state. */
export const STEP_STATE_KEYS: Record<StepState, string> = {
  done: "JR_state_done", current: "JR_state_current", upcoming: "JR_state_upcoming", blocked: "JR_state_blocked", failed: "JR_state_failed",
};
