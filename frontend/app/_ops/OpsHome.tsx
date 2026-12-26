"use client";
import { useCallback, useEffect, useState } from "react";
import type { FormEvent } from "react";
import { Button } from "../_design-system/components/Button";
import { Drawer } from "../_design-system/components/Drawer";
import { Icon } from "../_design-system/components/Icon";
import { Input } from "../_design-system/components/Field";
import { TabPanel, Tabs, useTabsId } from "../_design-system/components/Tabs";
import { useToast } from "../_design-system/components/Toast";
import { companyPath } from "../enterprise/_lib/api-client";
import { BizProblem } from "../enterprise/_lib/biz-ui";
import { dirOf, formatNumber } from "../enterprise/_lib/i18n";
import { OPS_TABS, canCreateTask, canPlan, canRun, hashForTab, tabFromHash } from "../enterprise/_lib/legacy-ops-logic";
import type { LegacyStats, OpsTab } from "../enterprise/_lib/legacy-ops-logic";
import { useSession } from "../enterprise/_lib/session";
import { RequirePermission } from "../enterprise/_lib/ui";
import { useAction } from "../enterprise/_lib/use-action";
import { useAsync } from "../enterprise/_lib/use-async";
import { CenterHeader, CenterSplit, SidePanel } from "../enterprise/_centers/CenterShell";
import { AgentsPanel } from "./AgentsPanel";
import { PlanningPanel } from "./PlanningPanel";
import { RecordsPanel } from "./RecordsPanel";
import { TasksWorkbench } from "./TasksWorkbench";

function NewTask({ open, onClose, onCreated }: { open: boolean; onClose: () => void; onCreated: () => void }) {
  const { t, client, orgId } = useSession();
  const toast = useToast();
  const act = useAction();
  const [title, setTitle] = useState(""); const [description, setDescription] = useState("");
  async function submit(e: FormEvent) {
    e.preventDefault(); if (act.busy || orgId === null) return;
    // same body as the classic form: priority is always "medium"
    const r = await act.run(() => client.post(companyPath(orgId, "/tasks"), { body: { title, description, priority: "medium" } }));
    if (r === undefined) return;
    toast.push("success", t("ops_n_created")); setTitle(""); setDescription(""); onClose(); onCreated();
  }
  return (
    <Drawer open={open} onClose={onClose} title={t("ops_n_title")} closeLabel={t("ui_closePanel")}
      footer={<><Button onClick={onClose}>{t("cancel")}</Button><Button variant="primary" type="submit" form="ops-new-task" loading={act.busy} disabled={title.trim().length < 2}>{act.busy ? t("bz_saving") : t("ops_n_submit")}</Button></>}>
      <form id="ops-new-task" onSubmit={submit} className="au-stack">
        <p className="au-note">{t("ops_n_hint")}</p>
        <Input label={t("ops_n_name")} required minLength={2} value={title} onChange={(e) => setTitle(e.target.value)} placeholder={t("ops_n_namePh")} />
        <div className="au-field"><label htmlFor="ops-nt-desc">{t("ops_f_desc")}</label>
          <textarea id="ops-nt-desc" className="au-textarea" rows={5} value={description} onChange={(e) => setDescription(e.target.value)} /></div>
        <BizProblem error={act.error} />
      </form>
    </Drawer>
  );
}

function OpsView() {
  const { t, lang, client, orgId, can } = useSession();
  const [preset, setPreset] = useState(0);
  const idBase = useTabsId();
  const [tab, setTab] = useState<OpsTab>("tasks");
  const [tick, setTick] = useState(0);
  const [newOpen, setNewOpen] = useState(false);
  const bump = useCallback(() => setTick((n) => n + 1), []);

  // old in-page anchors (#tasks, #ceo, #agents, #business-modules) still select the matching section
  useEffect(() => {
    const read = () => setTab(tabFromHash(window.location.hash));
    read(); window.addEventListener("hashchange", read);
    return () => window.removeEventListener("hashchange", read);
  }, []);
  const choose = (id: string) => { const next = id as OpsTab; setTab(next); try { history.replaceState(null, "", hashForTab(next)); } catch { /* ignore */ } };

  const fetchStats = useCallback(() => client.get<LegacyStats>(companyPath(orgId as number, "/dashboard")), [client, orgId, tick]); // eslint-disable-line react-hooks/exhaustive-deps
  const stats = useAsync(fetchStats, orgId !== null);

  const tabs = OPS_TABS.map((id) => ({ id, label: t(`ops_tab_${id}`) }));
  return (
    <>
      <CenterHeader title={t("ops_title")} purpose={t("ops_sub")} figuresLabel={t("ops_snapshot")}
        note={stats.status === "error" ? t("ops_snapshotError") : undefined}
        figures={([
          ["ops_stat_total", stats.data?.tasks_total], ["ops_stat_pending", stats.data?.tasks_pending, "warning"], ["ops_stat_approved", stats.data?.tasks_approved, "success"], ["ops_stat_rejected", stats.data?.tasks_rejected],
          ["ops_stat_agents", stats.data?.agents_total], ["ops_stat_customers", stats.data?.customers_total], ["ops_stat_projects", stats.data?.projects_total], ["ops_stat_products", stats.data?.products_total],
        ] as [string, number | undefined, ("warning" | "success")?][]).map(([k, v, tone]) => ({ id: k, label: t(k), value: v === undefined ? "—" : formatNumber(lang, v), tone }))}>
        <Button onClick={bump} loading={stats.status === "loading" && !!stats.data} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
        {canCreateTask(can) && <Button variant="primary" icon={<Icon name="plus" size={16} />} onClick={() => setNewOpen(true)}>{t("ops_newTask")}</Button>}
      </CenterHeader>
      <Tabs tabs={tabs} value={tab} onChange={choose} label={t("ops_tabsLabel")} dir={dirOf(lang)} idBase={idBase} />
      <TabPanel idBase={idBase} id="tasks" active={tab === "tasks"}>
        <CenterSplit asideLabel={t("CT_op_scope")} aside={<>
          <SidePanel id="ct-op-queue" title={t("CT_op_queue")} hint={t("CT_op_queueHint")}>
            <Button size="sm" onClick={() => setPreset((n) => n + 1)}>{t("CT_op_showPending", { n: stats.data ? formatNumber(lang, stats.data.tasks_pending) : "—" })}</Button>
          </SidePanel>
          <SidePanel id="ct-op-scope" title={t("CT_op_scope")}>
            <ul className="ct-list ct-scope">{([["CT_op_canCreate", canCreateTask(can)], ["CT_op_canReview", can("tasks.approve")], ["CT_op_canRun", canRun(can)], ["CT_op_canPlan", canPlan(can)]] as const).map(([k, ok]) => (
              <li key={k}><span>{t(k)}</span><span><Icon name={ok ? "check" : "lock"} size={14} />{t(ok ? "CT_op_allowed" : "CT_op_notAllowed")}</span></li>))}</ul>
          </SidePanel>
        </>}>
          <TasksWorkbench tick={tick} preset={preset} stats={stats.data} onChanged={bump} />
        </CenterSplit>
      </TabPanel>
      <TabPanel idBase={idBase} id="planning" active={tab === "planning"}><PlanningPanel onChanged={bump} /></TabPanel>
      <TabPanel idBase={idBase} id="agents" active={tab === "agents"}><AgentsPanel onChanged={bump} /></TabPanel>
      <TabPanel idBase={idBase} id="records" active={tab === "records"}><RecordsPanel /></TabPanel>
      <NewTask open={newOpen} onClose={() => setNewOpen(false)} onCreated={bump} />
      <p className="au-note ops-version">{t("ops_devNote")}</p>
    </>
  );
}

export default function OpsHome() {
  return <RequirePermission permission="tasks.read"><OpsView /></RequirePermission>;
}
