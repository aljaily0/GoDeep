import { Icon } from "./Icon";
import type { StepState } from "./ui-logic";

export interface ProgressStep { id: string; label: string; description?: string; state: StepState }

/**
 * Journey progress as an ordered list. The current (or blocked/failed) step has aria-current="step"; every step
 * states its status in text for assistive tech, and by marker shape on screen. Horizontal becomes vertical on mobile.
 */
export function ProgressSteps({ steps, label, stateLabels, orientation = "horizontal" }: {
  steps: ProgressStep[]; label: string; stateLabels: Record<StepState, string>; orientation?: "horizontal" | "vertical";
}) {
  return (
    <ol className={`au-steps au-steps--${orientation}`} aria-label={label}>
      {steps.map((s, i) => (
        <li key={s.id} className={`au-step au-step--${s.state}`} aria-current={s.state === "current" || s.state === "blocked" || s.state === "failed" ? "step" : undefined}>
          <span className="au-step-marker" aria-hidden="true">
            {s.state === "done" ? <Icon name="check" size={14} /> : s.state === "failed" ? <Icon name="close" size={14} />
              : s.state === "blocked" ? <Icon name="lock" size={14} /> : i + 1}
          </span>
          <span className="au-step-text">
            <span className="au-step-label">{s.label}</span>
            <span className="au-step-state">{stateLabels[s.state]}</span>
            {s.description && <span className="au-step-desc">{s.description}</span>}
          </span>
        </li>
      ))}
    </ol>
  );
}
