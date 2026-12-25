"use client";
import { KeyValueList } from "../../../_design-system/components/KeyValueList";
import { SkeletonGroup } from "../../../_design-system/components/Skeleton";
import { UnavailableState } from "../../../_design-system/components/States";
import { localDateTime } from "../../_governance/format";
import { Pill } from "../../_governance/parts";
import { parseAiPolicy } from "../../_lib/ai-governance-logic";
import { Ltr } from "../../_lib/centre-ui";
import { localeOf } from "../../_lib/i18n";
import { useSession } from "../../_lib/session";
import { ProblemAlert } from "../../_lib/ui";
import type { AsyncState } from "../../_lib/use-async";

/** Read-only view of GET /ai-policy (model routing). No control here changes a setting. */
export function AiPolicyTab({ res }: { res: AsyncState<unknown> & { reload: () => void } }) {
  const { t, lang } = useSession();
  if (res.status === "error") return <ProblemAlert error={res.error} onRetry={() => void res.reload()} />;
  if (res.data === null) return <SkeletonGroup label={t("loading")} lines={4} />;
  const p = parseAiPolicy(res.data);
  if (!p) return <UnavailableState title={t("GV_aip_unreadable")} />;
  const codes = (xs: string[]) => (xs.length ? <span className="aig-caps">{xs.map((x) => <span key={x} className="au-chip-static"><Ltr>{x}</Ltr></span>)}</span> : t("GV_none"));
  const onOff = (v: boolean | undefined) => (v === undefined ? null : <Pill tone={v ? "success" : "warning"} label={t(v ? "GV_state_on" : "GV_state_off")} />);
  return (
    <section className="au-panel au-stack" aria-label={t("GV_tab_aiPolicy")}>
      <p className="au-note">{t("GV_aip_note")}</p>
      {!p.configured && <p className="au-note" role="note">{t("GV_aip_default")}</p>}
      <KeyValueList emptyLabel={t("GV_none")} items={[
        { id: "external", label: t("GV_aip_external"), value: <Pill tone={p.externalEnabled ? "warning" : "success"} label={t(p.externalEnabled ? "GV_models_on" : "GV_models_off")} /> },
        { id: "class", label: t("GV_aip_maxClass"), value: p.maxClassification ? <Ltr mono>{p.maxClassification}</Ltr> : null },
        { id: "providers", label: t("GV_aip_providers"), value: codes(p.providers) },
        { id: "purposes", label: t("GV_aip_purposes"), value: codes(p.purposes) },
        { id: "redact", label: t("GV_aip_redact"), value: onOff(p.redactPii) },
        { id: "block", label: t("GV_aip_block"), value: onOff(p.blockInjection) },
        { id: "budgets", label: t("GV_aip_budgets"), value: p.budgets.length ? <ul className="aig-errs">{p.budgets.map((b) => <li key={b.key}><Ltr mono>{b.key}: {b.value}</Ltr></li>)}</ul> : t("GV_aip_noBudgets") },
        { id: "version", label: t("GV_aip_version"), value: p.configured ? <Ltr mono>v{p.version}</Ltr> : null },
        { id: "updated", label: t("GV_aip_updated"), value: localDateTime(localeOf(lang), p.updatedAt) },
      ]} />
    </section>
  );
}
