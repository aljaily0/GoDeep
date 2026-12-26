"use client";
import { useCallback, useState } from "react";
import { Button } from "../../_design-system/components/Button";
import { Icon } from "../../_design-system/components/Icon";
import { TabPanel, Tabs, useTabsId } from "../../_design-system/components/Tabs";
import { UnavailableState } from "../../_design-system/components/States";
import { Pill, PostureStrip } from "../_governance/parts";
import "../_governance/governance.css";
import { classifyGovProblem, egressPosture, egressView, parseAiPolicy, postureTone } from "../_lib/ai-governance-logic";
import type { Posture, ProvidersResponse } from "../_lib/ai-governance-logic";
import { orgPath } from "../_lib/api-client";
import { dirOf } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import { PageHeader, RequirePermission } from "../_lib/ui";
import { useAsync } from "../_lib/use-async";
import { AiPolicyTab } from "./_components/AiPolicyTab";
import { AuditTab } from "./_components/AuditTab";
import { PolicyTab } from "./_components/PolicyTab";
import { ProvidersTab } from "./_components/ProvidersTab";
import { TesterTab } from "./_components/TesterTab";
import { UsageTab } from "./_components/UsageTab";
import "./ai-governance.css";

function AiGovernance() {
  const { t, client, orgId, can, lang } = useSession();
  const idBase = useTabsId();
  const [tab, setTab] = useState("providers");
  const canManage = can("security.manage");
  const canTest = can("tasks.update");
  const loadProviders = useCallback(() => client.get<ProvidersResponse>(orgPath(orgId as number, "/ai-providers")), [client, orgId]);
  const providers = useAsync(loadProviders, orgId !== null);
  const loadEgress = useCallback(() => client.get<unknown>(orgPath(orgId as number, "/ai-egress-policy")), [client, orgId]);
  const egress = useAsync(loadEgress, orgId !== null);
  const loadAiPolicy = useCallback(() => client.get<unknown>(orgPath(orgId as number, "/ai-policy")), [client, orgId]);
  const aiPolicy = useAsync(loadAiPolicy, orgId !== null);
  const problem = providers.error ? classifyGovProblem(providers.error.status, providers.error.code) : null;

  // A failed load shows "unknown": a stale or missing answer is never presented as the current state.
  const view = egressView(egress.status === "error" ? null : egress.data);
  const platformOn = view.platformOn ?? (providers.status === "error" ? undefined : providers.data?.external_egress_enabled);
  const models = aiPolicy.status === "error" ? null : parseAiPolicy(aiPolicy.data);
  const state = (p: Posture) => <Pill tone={postureTone(p)} label={t(`GV_state_${p}`)} />;

  const tabs = [
    { id: "providers", label: t("AIG_tab_providers") },
    { id: "ai-policy", label: t("GV_tab_aiPolicy") },
    { id: "policy", label: t("AIG_tab_policy") },
    { id: "audit", label: t("AIG_tab_audit") },
    { id: "usage", label: t("GV_tab_usage") },
    ...(canTest ? [{ id: "tester", label: t("AIG_tab_tester") }] : []),
  ];
  const active = tabs.some((x) => x.id === tab) ? tab : "providers";
  const reload = () => { void providers.reload(); void egress.reload(); void aiPolicy.reload(); };

  return (
    <div className="gv-page aig-page">
      <PageHeader title={t("AIG_title")} description={t("AIG_subtitle")}>
        <Button onClick={reload} loading={providers.status === "loading" && providers.data !== null} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
      </PageHeader>
      {problem === "unavailable" ? <UnavailableState title={t("AIG_unavailableTitle")}>{t("AIG_unavailableBody")}</UnavailableState> : (
        <>
          <PostureStrip label={t("GV_posture_label")} items={[
            { id: "platform", label: t("GV_posture_platform"), icon: platformOn ? "globe" : "lock",
              value: <Pill tone={platformOn === true ? "warning" : platformOn === false ? "success" : "neutral"} label={t(platformOn === true ? "GV_state_on" : platformOn === false ? "GV_state_off" : "GV_state_unknown")} /> },
            { id: "egress", label: t("GV_posture_egress"), icon: "shield", value: state(egressPosture(platformOn, view.policy?.enabled)) },
            { id: "retrieval", label: t("GV_posture_retrieval"), icon: "shield", value: state(egressPosture(platformOn, view.policy?.retrieval_enabled)) },
            { id: "models", label: t("GV_posture_models"), icon: "server", value: state(egressPosture(platformOn, models?.externalEnabled)) },
          ]} />
          <div className="aig-guarantee">
            <Icon name="shield" size={18} />
            <div><p>{t("GV_defaultDeny")}</p><p>{t("AIG_guarantee")}</p></div>
          </div>
          {!canManage && <p className="aig-readonly">{t("AIG_readOnly")}</p>}
          <Tabs tabs={tabs} value={active} onChange={setTab} label={t("AIG_tabsLabel")} dir={dirOf(lang)} idBase={idBase} />
          <TabPanel idBase={idBase} id="providers" active={active === "providers"}>
            <ProvidersTab data={providers.data} loading={providers.status === "loading"} error={providers.error} reload={() => void providers.reload()} canManage={canManage} />
          </TabPanel>
          <TabPanel idBase={idBase} id="ai-policy" active={active === "ai-policy"}><AiPolicyTab res={aiPolicy} /></TabPanel>
          <TabPanel idBase={idBase} id="policy" active={active === "policy"}>
            <PolicyTab providerIds={(providers.data?.providers ?? []).map((p) => p.provider_id)} platformEgress={platformOn} canManage={canManage} onSaved={() => void egress.reload()} />
          </TabPanel>
          <TabPanel idBase={idBase} id="audit" active={active === "audit"}><AuditTab /></TabPanel>
          <TabPanel idBase={idBase} id="usage" active={active === "usage"}><UsageTab /></TabPanel>
          {canTest && <TabPanel idBase={idBase} id="tester" active={active === "tester"}><TesterTab /></TabPanel>}
        </>
      )}
    </div>
  );
}

export default function AiGovernancePage() {
  return <RequirePermission permission="security.read"><AiGovernance /></RequirePermission>;
}
