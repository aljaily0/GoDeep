"use client";
import { useState } from "react";
import { Banner } from "../../_design-system/components/Banner";
import { Drawer } from "../../_design-system/components/Drawer";
import { SegmentedControl } from "../../_design-system/components/SegmentedControl";
import { dirOf } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import { useIdempotencyKey } from "../_lib/use-idem";
import { ActMode } from "./ActMode";
import { AskMode } from "./AskMode";
import { PlanMode } from "./PlanMode";
import { MODES, addHistory } from "./logic";
import type { HistoryEntry, HistoryOutcome, Mode } from "./logic";
import "./assistant.css";

/** Mounted only while the panel is open, so drafts, answers and history are dropped on close (never persisted). */
function Content({ idem, onClose }: { idem: ReturnType<typeof useIdempotencyKey>; onClose: () => void }) {
  const { t, lang } = useSession();
  const [mode, setMode] = useState<Mode>("ask");
  const [history, setHistory] = useState<HistoryEntry[]>([]);
  const record = (m: Mode) => (label: string, outcome: HistoryOutcome) => setHistory((h) => addHistory(h, m, label, outcome));
  return (
    <div className="ast-root">
      <Banner tone="neutral" title={t("AST_chatTitle")}>{t("AST_chatBody")}</Banner>
      <SegmentedControl dir={dirOf(lang)} label={t("AST_modes")} value={mode} onChange={setMode}
        options={MODES.map((m) => ({ value: m, label: t(`AST_mode_${m}`) }))} />
      {/* all three stay mounted so switching modes keeps each draft */}
      <div hidden={mode !== "ask"}><AskMode active={mode === "ask"} record={record("ask")} /></div>
      <div hidden={mode !== "plan"}><PlanMode active={mode === "plan"} record={record("plan")} /></div>
      <div hidden={mode !== "act"}><ActMode active={mode === "act"} record={record("act")} idem={idem} onNavigate={onClose} /></div>
      {history.length > 0 && (
        <details className="ast-history">
          <summary>{t("AST_history", { n: history.length })}</summary>
          <p className="au-note">{t("AST_historyNote")}</p>
          <ul>{history.map((h) => (
            <li key={h.id}><span>{t(`AST_mode_${h.mode}`)}</span><bdi>{h.label}</bdi><span>{t(`AST_outcome_${h.outcome}`)}</span></li>))}</ul>
        </details>
      )}
    </div>
  );
}

export function AssistantPanel({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { t, orgId, org } = useSession();
  // kept outside the drawer so a retry of the same request after closing and reopening reuses its Idempotency-Key
  const idem = useIdempotencyKey();
  return (
    <Drawer open={open} onClose={onClose} size="lg" title={t("AST_name")} subtitle={<bdi>{org?.name}</bdi>} closeLabel={t("AST_close")}>
      <Content key={orgId ?? 0} idem={idem} onClose={onClose} />
    </Drawer>
  );
}
