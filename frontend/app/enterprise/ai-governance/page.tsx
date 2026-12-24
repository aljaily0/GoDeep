"use client";
import { useCallback, useState } from "react";
import { Button } from "../../_design-system/components/Button";
import { Icon } from "../../_design-system/components/Icon";
import { TabPanel, Tabs, useTabsId } from "../../_design-system/components/Tabs";
import { UnavailableState } from "../../_design-system/components/States";
import { classifyGovProblem } from "../_lib/ai-governance-logic";
import type { ProvidersResponse } from "../_lib/ai-governance-logic";
import { orgPath } from "../_lib/api-client";
import { dirOf } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import { PageHeader, RequirePermission } from "../_lib/ui";
import { useAsync } from "../_lib/use-async";
import { AuditTab } from "./_components/AuditTab";
import { PolicyTab } from "./_components/PolicyTab";
import { ProvidersTab } from "./_components/ProvidersTab";
import { TesterTab } from "./_components/TesterTab";
import "./ai-governance.css";

function AiGovernance() {
  const { t, client, orgId, can, lang } = useSession();
  const idBase = useTabsId();
  const [tab, setTab] = useState("providers");
  const canManage = can("security.manage");
  const canTest = can("tasks.update");
  const loadProviders = useCallback(() => client.get<ProvidersResponse>(orgPath(orgId as number, "/ai-providers")), [client, orgId]);
  const providers = useAsync(loadProviders, orgId !== null);
  const problem = providers.error ? classifyGovProblem(providers.error.status, providers.error.code) : null;

  const tabs = [
    { id: "providers", label: t("AIG_tab_providers") },
    { id: "policy", label: t("AIG_tab_policy") },
    { id: "audit", label: t("AIG_tab_audit") },
    ...(canTest ? [{ id: "tester", label: t("AIG_tab_tester") }] : []),
  ];
  const active = tabs.some((x) => x.id === tab) ? tab : "providers";

  return (
    <div className="aig-page">
      <PageHeader title={t("AIG_title")} description={t("AIG_subtitle")}>
        <Button onClick={() => void providers.reload()} loading={providers.status === "loading" && providers.data !== null} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
      </PageHeader>
      <p className="aig-guarantee"><Icon name="shield" size={16} />{t("AIG_guarantee")}</p>
      {!canManage && <p className="aig-readonly">{t("AIG_readOnly")}</p>}
      {problem === "unavailable" ? <UnavailableState title={t("AIG_unavailableTitle")}>{t("AIG_unavailableBody")}</UnavailableState> : (
        <>
          <Tabs tabs={tabs} value={active} onChange={setTab} label={t("AIG_tabsLabel")} dir={dirOf(lang)} idBase={idBase} />
          <TabPanel idBase={idBase} id="providers" active={active === "providers"}>
            <ProvidersTab data={providers.data} loading={providers.status === "loading"} error={providers.error} reload={() => void providers.reload()} canManage={canManage} />
          </TabPanel>
          <TabPanel idBase={idBase} id="policy" active={active === "policy"}>
            <PolicyTab providerIds={(providers.data?.providers ?? []).map((p) => p.provider_id)} platformEgress={providers.data?.external_egress_enabled} canManage={canManage} />
          </TabPanel>
          <TabPanel idBase={idBase} id="audit" active={active === "audit"}><AuditTab /></TabPanel>
          {canTest && <TabPanel idBase={idBase} id="tester" active={active === "tester"}><TesterTab /></TabPanel>}
        </>
      )}
    </div>
  );
}

export default function AiGovernancePage() {
  return <RequirePermission permission="security.read"><AiGovernance /></RequirePermission>;
}
