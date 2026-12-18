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
import { OPS_TABS, canCreateTask, hashForTab, tabFromHash } from "../enterprise/_lib/legacy-ops-logic";
import type { LegacyStats, OpsTab } from "../enterprise/_lib/legacy-ops-logic";
import { useSession } from "../enterprise/_lib/session";
import { PageHeader, RequirePermission } from "../enterprise/_lib/ui";
import { useAction } from "../enterprise/_lib/use-action";
import { useAsync } from "../enterprise/_lib/use-async";
import { AgentsPanel } from "./AgentsPanel";
import { PlanningPanel } from "./PlanningPanel";
import { RecordsPanel } from "./RecordsPanel";
import { TasksWorkbench } from "./TasksWorkbench";

/** The numbers the classic dashboard showed, from GET /dashboard, as a compact strip (nothing derived or invented). */
function Snapshot({ stats, error, loading }: { stats: LegacyStats | null; error: boolean; loading: boolean }) {
  const { t, lang } = useSession();
  const items: [string, number | undefined][] = [
    ["ops_stat_total", stats?.tasks_total], ["ops_stat_pending", stats?.tasks_pending], ["ops_stat_approved", stats?.tasks_approved], ["ops_stat_rejected", stats?.tasks_rejected],
    ["ops_stat_agents", stats?.agents_total], ["ops_stat_customers", stats?.customers_total], ["ops_stat_projects", stats?.projects_total], ["ops_stat_products", stats?.products_total],
  ];
  return (
    <section className="ops-snapshot" aria-label={t("ops_snapshot")} aria-busy={loading}>
      <dl>{items.map(([k, v]) => (
        <div key={k}><dt>{t(k)}</dt><dd>{v === undefined ? "—" : formatNumber(lang, v)}</dd></div>))}</dl>
      {error && <p className="au-note" role="status">{t("ops_snapshotError")}</p>}
    </section>
  );
}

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
  const { t, lang, client, orgId, role } = useSession();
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
      <PageHeader title={t("ops_title")} description={t("ops_sub")}>
        <Button onClick={bump} loading={stats.status === "loading" && !!stats.data} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
        {canCreateTask(role) && <Button variant="primary" icon={<Icon name="plus" size={16} />} onClick={() => setNewOpen(true)}>{t("ops_newTask")}</Button>}
      </PageHeader>
      <Snapshot stats={stats.data} error={stats.status === "error"} loading={stats.status === "loading"} />
      <Tabs tabs={tabs} value={tab} onChange={choose} label={t("ops_tabsLabel")} dir={dirOf(lang)} idBase={idBase} />
      <TabPanel idBase={idBase} id="tasks" active={tab === "tasks"}><TasksWorkbench tick={tick} stats={stats.data} onChanged={bump} /></TabPanel>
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
