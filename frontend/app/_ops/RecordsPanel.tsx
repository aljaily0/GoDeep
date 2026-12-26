"use client";
import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import type { FormEvent } from "react";
import { Button } from "../_design-system/components/Button";
import { Drawer } from "../_design-system/components/Drawer";
import { Icon } from "../_design-system/components/Icon";
import { Input } from "../_design-system/components/Field";
import { EmptyState, LoadingState } from "../_design-system/components/States";
import { useToast } from "../_design-system/components/Toast";
import { companyPath } from "../enterprise/_lib/api-client";
import { BizProblem } from "../enterprise/_lib/biz-ui";
import { CUSTOMER_STAGES } from "../enterprise/_lib/business-logic";
import { formatNumber } from "../enterprise/_lib/i18n";
import {
  DEDICATED_PAGE, EMPTY_RECORD_FORM, PAGED_MODULES, PRODUCT_STATUS_OPTIONS, PROJECT_STATUS_OPTIONS, buildRecordBody, canCreateRecord, readableModules, recordStateText, recordSummary,
} from "../enterprise/_lib/legacy-ops-logic";
import type { RecordForm, RecordModule } from "../enterprise/_lib/legacy-ops-logic";
import { useSession } from "../enterprise/_lib/session";
import { useAction } from "../enterprise/_lib/use-action";
import { useAsync } from "../enterprise/_lib/use-async";

const LIMIT = 50;
type Raw = Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
interface Loaded { items: Raw[]; total: number }

/** The classic "business modules" panel: browse nine company record types, create the ones the role may create. */
export function RecordsPanel() {
  const { t, lang, client, orgId, role, can } = useSession();
  const toast = useToast();
  const modules = readableModules(can, role);
  const [chosen, setModule] = useState<RecordModule>("customers");
  const module: RecordModule = modules.includes(chosen) ? chosen : modules[0] ?? "notifications";
  const [offset, setOffset] = useState(0);
  const [tick, setTick] = useState(0);
  const [newOpen, setNewOpen] = useState(false);
  const [form, setForm] = useState<RecordForm>(EMPTY_RECORD_FORM);
  const [formError, setFormError] = useState("");
  const create = useAction();
  const paged = PAGED_MODULES.includes(module);
  useEffect(() => { setOffset(0); }, [module, orgId]);

  const fetchList = useCallback(async (): Promise<Loaded> => {
    const d = await client.get<Raw[] | { items?: Raw[]; total?: number; offset?: number }>(companyPath(orgId as number, `/${module}`), paged ? { query: { limit: LIMIT, offset } } : undefined);
    const items = Array.isArray(d) ? d : d.items || [];
    return { items, total: Array.isArray(d) ? items.length : Number(d.total ?? items.length) };
  }, [client, orgId, module, paged, offset, tick]); // eslint-disable-line react-hooks/exhaustive-deps
  const list = useAsync(fetchList, orgId !== null && modules.length > 0);
  const items = list.data?.items ?? [], total = list.data?.total ?? 0;
  const canCreate = canCreateRecord(module, can, role);
  const modLabel = (m: string) => t(`ops_mod_${m}`);
  const set = (k: keyof RecordForm, v: string) => setForm((f) => ({ ...f, [k]: v }));

  async function submit(e: FormEvent) {
    e.preventDefault(); if (create.busy || orgId === null) return;
    setFormError("");
    const built = buildRecordBody(module, form);
    if ("error" in built) { setFormError(t("ops_r_badConfig")); return; }
    const r = await create.run(() => client.post(companyPath(orgId, `/${module}`), { body: built.body }));
    if (r === undefined) return;
    toast.push("success", t("bz_saved")); setNewOpen(false); setForm(EMPTY_RECORD_FORM); setTick((n) => n + 1);
  }

  const nameField = module === "customers" || module === "projects" || module === "products" || module === "automations";
  const dedicated = DEDICATED_PAGE[module];
  return (
    <div className="ops-records">
      <nav className="ops-modules" aria-label={t("ops_r_modules")}>
        {modules.map((m) => (
          <button key={m} type="button" className="ops-module" aria-pressed={m === module} onClick={() => { setModule(m); create.clear(); }}>{modLabel(m)}</button>))}
      </nav>
      <section className="ops-panel" aria-labelledby="rc-h">
        <header>
          <div><h2 id="rc-h">{modLabel(module)}</h2><p>{t(["agent-executions", "notifications", "audit"].includes(module) ? "ops_r_subReadonly" : "ops_r_subEditable")}</p></div>
          <div className="au-inline">
            {dedicated && <Link href={dedicated} className="au-btn au-btn--secondary au-btn--sm">{t("ops_r_openPage")}<Icon name="external" size={14} className="au-mirror" /></Link>}
            <Button size="sm" onClick={() => void list.reload()} loading={list.status === "loading" && !!list.data} icon={<Icon name="refresh" size={14} />}>{t("refresh")}</Button>
            {canCreate && <Button size="sm" variant="primary" icon={<Icon name="plus" size={14} />} onClick={() => { setNewOpen(true); create.clear(); setFormError(""); }}>{t("ops_r_new")}</Button>}
          </div>
        </header>
        {module === "automations" && <p className="au-note"><Icon name="info" size={14} /> {t("ops_r_autoNote")}</p>}
        <BizProblem error={list.error} onRetry={() => void list.reload()} />
        {list.status === "loading" && !list.data ? <LoadingState label={t("loading")} />
          : list.data && items.length === 0 ? <EmptyState icon="inbox" title={t("ops_r_empty")} />
          : list.data && (
            <div className="au-table-wrap" role="region" aria-label={modLabel(module)} tabIndex={0}>
              <table className="au-table au-table--stack">
                <caption className="au-sr-only">{modLabel(module)}</caption>
                <thead><tr><th scope="col">{t("bz_id")}</th><th scope="col">{t("ops_r_colData")}</th><th scope="col">{t("ops_r_colState")}</th></tr></thead>
                <tbody>{items.map((x, i) => {
                  const s = recordSummary(x);
                  return (
                    <tr key={x.id ?? `${i}-${JSON.stringify(x).slice(0, 40)}`}>
                      <td><span className="au-cell-label">{t("bz_id")}</span><bdi dir="ltr">{s.id}</bdi></td>
                      <td><span className="au-cell-label">{t("ops_r_colData")}</span><span dir="auto">{s.primary}</span>
                        <details className="ops-raw"><summary>{t("ops_r_raw")}</summary><pre className="au-pre" dir="ltr">{JSON.stringify(x, null, 2)}</pre></details></td>
                      <td><span className="au-cell-label">{t("ops_r_colState")}</span><span dir="auto">{recordStateText(module, x, t)}</span></td>
                    </tr>);
                })}</tbody>
              </table>
            </div>)}
        {list.data && (
          <div className="pagination-bar">
            <span className="muted" role="status">{t("ops_r_count", { total: formatNumber(lang, total), shown: formatNumber(lang, items.length) })}</span>
            {paged && <div className="au-inline">
              <Button size="sm" disabled={list.status === "loading" || offset === 0} onClick={() => setOffset(Math.max(0, offset - LIMIT))}>{t("ops_prev")}</Button>
              <Button size="sm" disabled={list.status === "loading" || offset + items.length >= total} onClick={() => setOffset(offset + LIMIT)}>{t("ops_next")}</Button>
            </div>}
          </div>)}
      </section>

      <Drawer open={newOpen} onClose={() => setNewOpen(false)} title={t("ops_r_newIn", { module: modLabel(module) })} closeLabel={t("ui_closePanel")}
        footer={<>
          <Button onClick={() => setNewOpen(false)}>{t("cancel")}</Button>
          <Button variant="primary" type="submit" form="rc-form" loading={create.busy}>{create.busy ? t("bz_saving") : t("bz_save")}</Button>
        </>}>
        <form id="rc-form" onSubmit={submit} className="au-stack">
          {nameField && <Input label={t("bz_name")} required minLength={2} value={form.name} onChange={(e) => set("name", e.target.value)} />}
          {module === "customers" && <>
            <Input label={t("bz_email")} type="email" dir="ltr" value={form.email} onChange={(e) => set("email", e.target.value)} />
            <div className="au-field"><label htmlFor="rc-stage">{t("bz_cu_stage")}</label>
              <select id="rc-stage" className="au-select au-select--field" value={form.stage} onChange={(e) => set("stage", e.target.value)}>
                {CUSTOMER_STAGES.map((s) => <option key={s} value={s}>{t(`bz_cu_stage_${s}`)}</option>)}</select></div></>}
          {(module === "projects" || module === "products") && <>
            <div className="au-field"><label htmlFor="rc-desc">{t("ops_f_desc")}</label><textarea id="rc-desc" className="au-textarea" rows={3} value={form.description} onChange={(e) => set("description", e.target.value)} /></div>
            <div className="au-field"><label htmlFor="rc-status">{t("ops_f_state")}</label>
              <select id="rc-status" className="au-select au-select--field" value={form.status} onChange={(e) => set("status", e.target.value)}>
                {(module === "projects" ? PROJECT_STATUS_OPTIONS : PRODUCT_STATUS_OPTIONS).map((x) => <option key={x} value={x}>{t(`${module === "projects" ? "bz_pj_status_" : "bz_pd_stage_"}${x}`)}</option>)}</select></div></>}
          {module === "products" && (
            <div className="au-field"><label htmlFor="rc-type">{t("ops_f_productType")}</label>
              <select id="rc-type" className="au-select au-select--field" value={form.product_type} onChange={(e) => set("product_type", e.target.value)}>
                {["digital", "saas", "service"].map((x) => <option key={x} value={x}>{t(`ops_pt_${x}`)}</option>)}</select></div>)}
          {module === "finance" && <>
            <div className="au-field"><label htmlFor="rc-et">{t("ops_f_entryType")}</label>
              <select id="rc-et" className="au-select au-select--field" value={form.entry_type} onChange={(e) => set("entry_type", e.target.value)}>
                <option value="income">{t("ops_et_income")}</option><option value="expense">{t("ops_et_expense")}</option></select></div>
            <Input label={t("ops_f_desc")} required minLength={2} value={form.description} onChange={(e) => set("description", e.target.value)} />
            <Input label={t("ops_f_amount")} type="number" min="0.01" step="0.01" required dir="ltr" value={form.amount} onChange={(e) => set("amount", e.target.value)} />
            <Input label={t("ops_f_currency")} maxLength={3} dir="ltr" value={form.currency} onChange={(e) => set("currency", e.target.value.toUpperCase())} />
            <Input label={t("ops_f_category")} value={form.category} onChange={(e) => set("category", e.target.value)} /></>}
          {module === "knowledge" && <>
            <Input label={t("ops_f_docTitle")} required value={form.title} onChange={(e) => set("title", e.target.value)} />
            <div className="au-field"><label htmlFor="rc-body">{t("ops_f_text")}</label><textarea id="rc-body" className="au-textarea" rows={6} required value={form.body} onChange={(e) => set("body", e.target.value)} /></div></>}
          {module === "automations" && <>
            <div className="au-field"><label htmlFor="rc-ev">{t("ops_f_event")}</label>
              <select id="rc-ev" className="au-select au-select--field" value={form.trigger_event} onChange={(e) => set("trigger_event", e.target.value)}>
                {["task.created", "task.overdue", "task.completed"].map((x) => <option key={x} value={x}>{t(`ops_ev_${x.replace(".", "_")}`)}</option>)}</select></div>
            <div className="au-field"><label htmlFor="rc-ac">{t("ops_f_action")}</label>
              <select id="rc-ac" className="au-select au-select--field" value={form.action_type} onChange={(e) => set("action_type", e.target.value)}>
                {["notify_admin", "create_followup_task"].map((x) => <option key={x} value={x}>{t(`ops_ac_${x}`)}</option>)}</select></div>
            <Input label={t("ops_f_config")} dir="ltr" value={form.config} onChange={(e) => set("config", e.target.value)} hint={t("ops_r_autoNote")} /></>}
          {formError && <div className="ent-alert ent-alert-error" role="alert"><strong>{formError}</strong></div>}
          <BizProblem error={create.error} />
        </form>
      </Drawer>
    </div>
  );
}
