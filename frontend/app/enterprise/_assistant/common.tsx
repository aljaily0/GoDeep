"use client";
import { useEffect, useRef } from "react";
import type { RefObject } from "react";
import { Banner } from "../../_design-system/components/Banner";
import { reasonLabel } from "../_lib/ai-governance-logic";
import type { ApiProblemError } from "../_lib/api-client";
import { useSession } from "../_lib/session";
import { describeProblem } from "./logic";
import type { Availability, HistoryOutcome } from "./logic";

export type RecordFn = (label: string, outcome: HistoryOutcome) => void;

/** A refused or failed call is never shown as a result: the server's reason, code and correlation id, as sent. */
export function Problem({ error }: { error: ApiProblemError | null }) {
  const { t } = useSession();
  if (!error) return null;
  const p = describeProblem(error);
  return (
    <Banner tone={p.kind === "denied" || p.kind === "error" || p.kind === "network" || p.kind === "forbidden" ? "error" : "warning"} title={t(`AST_problem_${p.kind}`)} live>
      <p dir="auto">{p.detail}</p>
      {p.reasons.length > 0 && <ul className="ast-codes">{p.reasons.map((r) => <li key={r}><bdi>{reasonLabel(t, r)}</bdi></li>)}</ul>}
      {p.code && <p className="ast-meta">{t("errorCode")}: <code dir="ltr">{p.code}</code></p>}
      {p.correlationId && <p className="ast-meta">{t("correlationId")}: <code dir="ltr">{p.correlationId}</code></p>}
    </Banner>
  );
}

/** Why a capability cannot be used; renders nothing when it can. */
export function Gate({ a }: { a: Availability }) {
  const { t } = useSession();
  if (a.state === "ok") return null;
  if (a.state === "checking") return <p className="au-note" role="status">{t("AST_checking")}</p>;
  return (
    <Banner tone="warning" title={t(a.state === "denied" ? "AST_noAccess" : "AST_unverified")}>
      <span>{t("AST_requires")} </span>{a.missing.map((m) => <code key={m} dir="ltr" className="ast-perm">{m}</code>)}
    </Banner>
  );
}

/** Moves focus to `ref` each time `on` becomes true (confirm step, result). */
export function useFocusWhen(ref: RefObject<HTMLElement | null>, on: boolean) {
  useEffect(() => { if (on) ref.current?.focus(); }, [ref, on]);
}

/**
 * A focused control that disappears or becomes disabled drops focus to <body>, outside the drawer's focus trap and its
 * Escape handler. This puts focus back on the mode's root.
 */
export function useKeepFocus(active: boolean) {
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => { if (active && document.activeElement === document.body) root.current?.focus(); });
  return root;
}
