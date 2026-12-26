"use client";
import { Fragment, useCallback, useEffect, useMemo, useState } from "react";
import type { FormEvent } from "react";
import { Badge } from "../_design-system/components/Badge";
import { Button } from "../_design-system/components/Button";
import { ConfirmDialog } from "../_design-system/components/ConfirmDialog";
import { Dialog } from "../_design-system/components/Dialog";
import { Drawer } from "../_design-system/components/Drawer";
import { FilterBar, FilterChips } from "../_design-system/components/FilterBar";
import { Icon } from "../_design-system/components/Icon";
import { EmptyState, LoadingState } from "../_design-system/components/States";
import { toneForStatus } from "../_design-system/components/Badge";
import { useToast } from "../_design-system/components/Toast";
import { ApiProblemError, companyPath } from "../enterprise/_lib/api-client";
import { BizProblem } from "../enterprise/_lib/biz-ui";
import { formatDate, formatNumber } from "../enterprise/_lib/i18n";
import {
  LEGACY_STATUSES, TASK_PAGE_SIZE, actionDirectiveTasks, batches, canRun, hasNext, hasPrev, historyActionKey, internalActionRows, isSelectable,
  lifecycleRows, pageRange, priorityText, pruneSelection, routingRows, splitReportTasks, startableIds, statusText, tasksToCsv, toggleId, validOffset,
} from "../enterprise/_lib/legacy-ops-logic";
import type { LegacyStats, LegacyTask, ResultRow } from "../enterprise/_lib/legacy-ops-logic";
import { useSession } from "../enterprise/_lib/session";
import { useAction } from "../enterprise/_lib/use-action";
import { toProblem, useAsync } from "../enterprise/_lib/use-async";
import { TaskDrawer } from "./TaskDrawer";

interface TaskPage { items: LegacyTask[]; total: number }
type Confirm = null | { kind: "reports" | "actions" | "auto"; ids: number[]; reportIds?: number[]; generalIds?: number[]; text: string };
type Notice = null | { tone: "ok" | "warn"; text: string; extra?: string };
interface Preview { title: string; summary: string; rows: ResultRow[] }

const PRIORITY_TONE: Record<string, "neutral" | "info" | "warning" | "error"> = { low: "neutral", medium: "info", high: "warning", urgent: "error" };

export function TasksWorkbench({ tick, preset = 0, stats, onChanged }: { tick: number; /** bumped by the side panel: show the review queue */ preset?: number; stats: LegacyStats | null; onChanged: () => void }) {
  const { t, lang, client, orgId, can, me } = useSession();
  const toast = useToast();
  const [status, setStatus] = useState("");
  const [queryInput, setQueryInput] = useState("");
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<number[]>([]);
  const [openId, setOpenId] = useState<number | null>(null);
  const [notice, setNotice] = useState<Notice>(null);
  const [confirm, setConfirm] = useState<Confirm>(null);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [helpOpen, setHelpOpen] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [history, setHistory] = useState<Record<string, any>[] | null>(null); // eslint-disable-line @typescript-eslint/no-explicit-any
  const [historyError, setHistoryError] = useState<ApiProblemError | null>(null);
  const bulk = useAction();
  const run = bulk.run;

  // company switch from the shell: start again from page 1 with a clean selection
  useEffect(() => { setOffset(0); setSelected([]); setOpenId(null); setHistory(null); setNotice(null); setStatus(""); setQueryInput(""); setSearch(""); }, [orgId]);

  useEffect(() => { if (preset > 0) { setStatus("pending"); setSelected([]); setOffset(0); } }, [preset]);

  const fetchTasks = useCallback(() => client.get<TaskPage>(companyPath(orgId as number, "/tasks"), {
    query: { limit: TASK_PAGE_SIZE, offset, status: status || undefined, search: search.trim() || undefined },
  }), [client, orgId, offset, status, search, tick]); // eslint-disable-line react-hooks/exhaustive-deps
  const list = useAsync(fetchTasks, orgId !== null);
  const tasks = list.data?.items ?? [];
  const total = Number(list.data?.total ?? tasks.length);
  const range = pageRange(offset, tasks.length, total);
  const base = (suffix: string) => companyPath(orgId as number, suffix);
  const selectedTasks = useMemo(() => tasks.filter((x) => selected.includes(x.id)), [tasks, selected]);
  const open = openId !== null ? tasks.find((x) => x.id === openId) ?? null : null;
  const runnable = canRun(can);
  const filtered = status !== "" || search.trim() !== "";

  useEffect(() => { setSelected((s) => pruneSelection(s, tasks)); }, [list.data]); // eslint-disable-line react-hooks/exhaustive-deps

  const statusLabel = (s: string) => statusText(s, t);
  const countFor = (s: string): number | undefined => {
    if (!stats) return undefined;
    return s === "" ? stats.tasks_total : s === "pending" ? stats.tasks_pending : s === "approved" ? stats.tasks_approved : s === "rejected" ? stats.tasks_rejected : undefined;
  };

  function applyFilters(e?: FormEvent) { e?.preventDefault(); setSelected([]); setOffset(0); setSearch(queryInput); }
  function clearFilters() { setStatus(""); setQueryInput(""); setSearch(""); setSelected([]); setOffset(0); }
  function pickStatus(v: string) { setStatus(v); setSelected([]); setOffset(0); }
  function goto(next: number) { if (!validOffset(next, total)) return; setSelected([]); setOffset(next); }

  async function loadHistory() {
    setHistoryError(null);
    try { const r = await client.get<{ items?: Record<string, any>[] }>(base("/tasks/execution-history"), { query: { limit: 100 } }); setHistory(r.items || []); } // eslint-disable-line @typescript-eslint/no-explicit-any
    catch (e) { setHistoryError(toProblem(e)); }
  }
  const refreshAfterRun = async () => { onChanged(); if (history !== null) await loadHistory(); };

  // ---- bulk actions: same endpoints and bodies as the classic page ----
  const post = <R,>(suffix: string, ids: number[]) => client.post<R>(base(suffix), { body: { task_ids: ids } });
  const ids = selected;

  async function startSelected() {
    setNotice(null);
    const r = await run(async () => { const res = await post<{ count: number }>("/tasks/start-bulk", ids); setSelected([]); await refreshAfterRun(); return res; });
    if (r) setNotice({ tone: "ok", text: t("ops_m_started", { n: r.count }) });
  }
  async function exportZip() {
    setNotice(null);
    const r = await run(async () => {
      const blob = await client.postBlob(base("/tasks/export-bulk"), { body: { task_ids: ids } });
      const url = URL.createObjectURL(blob); const a = document.createElement("a");
      a.href = url; a.download = `task-outputs-company-${orgId}.zip`; document.body.appendChild(a); a.click(); a.remove(); URL.revokeObjectURL(url);
      return true;
    });
    if (r) setNotice({ tone: "ok", text: t("ops_m_zip", { n: ids.length }) });
  }
  async function showLifecycle() {
    const r = await run(() => post<{ items?: Record<string, any>[]; message?: string }>("/tasks/lifecycle-summary", ids)); // eslint-disable-line @typescript-eslint/no-explicit-any
    if (r) setPreview({ title: t("ops_r_lifecycle"), summary: r.message || t("ops_r_lifecycleDefault"), rows: lifecycleRows(r.items || [], t) });
  }
  async function previewActions() {
    setNotice(null);
    const r = await run(() => post<{ items?: Record<string, any>[]; valid: number; invalid: number }>("/tasks/preview-internal-actions", ids)); // eslint-disable-line @typescript-eslint/no-explicit-any
    if (!r) return;
    const text = t("ops_m_actionsPreview", { valid: r.valid, invalid: r.invalid });
    setPreview({ title: t("ops_r_actions"), summary: text, rows: internalActionRows(r.items || [], t) }); setNotice({ tone: "ok", text });
  }
  async function previewRouting() {
    setNotice(null);
    const r = await run(() => post<{ items?: Record<string, any>[]; executable: number; blocked: number }>("/tasks/preview-routing", ids)); // eslint-disable-line @typescript-eslint/no-explicit-any
    if (!r) return;
    const text = t("ops_m_routing", { ok: r.executable, blocked: r.blocked });
    setPreview({ title: t("ops_r_routing"), summary: text, rows: routingRows(r.items || [], t) }); setNotice({ tone: "ok", text });
  }
  function askReports() { setConfirm({ kind: "reports", ids, text: t("ops_c_reports") }); }
  function askActions() {
    const found = actionDirectiveTasks(selectedTasks);
    if (!found.length) { setNotice({ tone: "warn", text: t("ops_e_noDirective") }); return; }
    setConfirm({ kind: "actions", ids: found.map((x) => x.id), text: t("ops_c_actions", { n: found.length }) });
  }
  function askAuto() {
    const { reports, general } = splitReportTasks(selectedTasks);
    setConfirm({ kind: "auto", ids, reportIds: reports.map((x) => x.id), generalIds: general.map((x) => x.id), text: t("ops_c_auto", { r: reports.length, g: general.length }) });
  }
  async function runConfirmed() {
    const c = confirm; if (!c) return;
    setNotice(null);
    let extra: string | undefined; let text = "";
    const r = await run(async () => {
      if (c.kind === "reports") {
        const res = await post<{ succeeded: number; skipped_or_failed: number }>("/tasks/run-internal-reports", c.ids);
        text = t("ops_m_reports", { ok: res.succeeded, skip: res.skipped_or_failed });
        if (res.skipped_or_failed > 0) extra = t("ops_w_reports");
      } else if (c.kind === "actions") {
        const res = await post<{ succeeded: number; failed: number }>("/tasks/run-internal-actions", c.ids);
        text = t("ops_m_actions", { ok: res.succeeded, failed: res.failed });
        if (res.failed > 0) extra = t("ops_w_actions");
      } else {
        let rOk = 0, rFail = 0, aOk = 0, aFail = 0;
        for (const b of batches(c.reportIds ?? [])) { const res = await post<{ succeeded?: number; skipped_or_failed?: number }>("/tasks/run-internal-reports", b); rOk += res.succeeded || 0; rFail += res.skipped_or_failed || 0; }
        for (const b of batches(c.generalIds ?? [])) { const res = await post<{ succeeded?: number; failed?: number }>("/tasks/execute-bulk", b); aOk += res.succeeded || 0; aFail += res.failed || 0; }
        text = t("ops_m_auto", { r: rOk, a: aOk, f: rFail + aFail });
        if (rFail + aFail > 0) extra = t("ops_w_auto");
        setSelected([]);
      }
      await refreshAfterRun();
      return true;
    });
    setConfirm(null);
    if (r) setNotice({ tone: extra ? "warn" : "ok", text, extra });
  }
  async function generateAi() {
    setNotice(null); let extra: string | undefined; let text = "";
    const r = await run(async () => {
      const res = await post<{ succeeded: number; failed: number }>("/tasks/execute-bulk", ids);
      setSelected([]); await refreshAfterRun();
      text = t("ops_m_ai", { ok: res.succeeded, failed: res.failed }); if (res.failed > 0) extra = t("ops_w_ai");
      return true;
    });
    if (r) setNotice({ tone: extra ? "warn" : "ok", text, extra });
  }

  function exportCsv() {
    const blob = new Blob(["\uFEFF" + tasksToCsv(tasks)], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob); const a = document.createElement("a");
    a.href = url; a.download = "ai-business-os-tasks.csv"; a.click(); URL.revokeObjectURL(url);
  }

  const none = selected.length === 0;
  const statusOptions = LEGACY_STATUSES.map((s) => ({ value: s, label: statusLabel(s), count: countFor(s) }));

  return (
    <div className="ops-work">
      <FilterBar label={t("ui_filters")}
        summary={list.status !== "loading" || list.data ? <>{t("ops_range", { from: formatNumber(lang, range.from), to: formatNumber(lang, range.to), total: formatNumber(lang, range.total) })} · {t("ops_serverNote")}</> : undefined}
        actions={<>
          {filtered && <Button size="sm" variant="ghost" onClick={clearFilters}>{t("ui_clear")}</Button>}
          <Button size="sm" onClick={() => { setHistoryOpen(true); void loadHistory(); }} icon={<Icon name="clock" size={14} />}>{t("ops_history")}</Button>
          <Button size="sm" onClick={exportCsv} disabled={tasks.length === 0} icon={<Icon name="list" size={14} />}>{t("ops_csv")}</Button>
        </>}>
        <div className="au-filter">
          <FilterChips label={t("ops_filterStatus")} value={status} onChange={pickStatus} allLabel={{ value: "", label: t("ui_all"), count: countFor("") }} options={statusOptions} />
        </div>
        <form className="au-filter au-filter--grow ops-searchform" onSubmit={applyFilters} role="search" aria-label={t("ops_search")}>
          <label htmlFor="ops-q">{t("ops_search")}</label>
          <div className="ops-searchrow">
            <div className="au-search"><Icon name="search" /><input id="ops-q" type="search" className="au-input" value={queryInput} placeholder={t("ops_searchPh")} onChange={(e) => setQueryInput(e.target.value)} /></div>
            <Button type="submit" size="sm" disabled={list.status === "loading"}>{t("ops_apply")}</Button>
          </div>
        </form>
      </FilterBar>

      <div className="ops-selectbar">
        <Button size="sm" variant="ghost" onClick={() => setSelected(startableIds(tasks))} disabled={startableIds(tasks).length === 0}>{t("ops_selectStartable")}</Button>
        {!none && <Button size="sm" variant="ghost" onClick={() => setSelected([])}>{t("ops_clearSel")}</Button>}
        <span className="au-note">{t("ops_selectHint")}</span>
      </div>

      {notice && (
        <div className={`au-banner au-banner--${notice.tone === "ok" ? "success" : "warning"}`} role="status">
          <Icon name={notice.tone === "ok" ? "check" : "alert"} size={18} />
          <div><strong>{notice.text}</strong>{notice.extra && <small>{notice.extra}</small>}</div>
          <button type="button" className="au-icon-btn" aria-label={t("close")} title={t("close")} onClick={() => setNotice(null)}><Icon name="close" size={16} /></button>
        </div>
      )}
      <BizProblem error={bulk.error ?? list.error} onRetry={list.error ? () => void list.reload() : undefined} />

      {list.status === "loading" && !list.data ? <LoadingState label={t("loading")} />
        : list.data && tasks.length === 0 ? <EmptyState icon="tasks" title={filtered ? t("ops_emptyFiltered") : t("ops_empty")} action={filtered ? <Button size="sm" onClick={clearFilters}>{t("ui_clear")}</Button> : undefined} />
        : list.data && (
          <ul className="ops-list" aria-label={t("ops_tab_tasks")} aria-busy={list.status === "loading"}>
            {tasks.map((task) => {
              const sel = selected.includes(task.id), able = isSelectable(task.status);
              return (
                <li key={task.id} className={`ops-row${sel ? " is-selected" : ""}`}>
                  <input type="checkbox" className="ops-check" checked={sel} disabled={!able} aria-label={t("ops_select", { title: task.title })}
                    title={able ? undefined : t("ops_selectDisabled")} onChange={(e) => setSelected((s) => toggleId(s, task.id, e.target.checked))} />
                  <div className="ops-row-main">
                    <button type="button" className="ops-row-title" aria-haspopup="dialog" onClick={() => setOpenId(task.id)}>{task.title}</button>
                    {task.description && <p className="ops-row-desc">{task.description}</p>}
                    <span className="ops-row-meta"><bdi dir="ltr">#{task.id}</bdi>{task.due_at && <span>{t("ops_due")}: {formatDate(lang, task.due_at)}</span>}</span>
                  </div>
                  <div className="ops-row-badges">
                    <Badge tone={PRIORITY_TONE[task.priority] ?? "neutral"}>{priorityText(task.priority, t)}</Badge>
                    <Badge tone={toneForStatus(task.status)}>{statusLabel(task.status)}</Badge>
                  </div>
                </li>
              );
            })}
          </ul>
        )}

      {list.data && total > 0 && (
        <div className="pagination-bar" aria-label={t("ops_pager")}>
          <span className="muted" role="status">{t("ops_range", { from: formatNumber(lang, range.from), to: formatNumber(lang, range.to), total: formatNumber(lang, range.total) })}</span>
          <div className="au-inline">
            <Button size="sm" disabled={list.status === "loading" || !hasPrev(offset)} onClick={() => goto(Math.max(0, offset - TASK_PAGE_SIZE))}>{t("ops_prev")}</Button>
            <Button size="sm" disabled={list.status === "loading" || !hasNext(offset, total)} onClick={() => goto(offset + TASK_PAGE_SIZE)}>{t("ops_next")}</Button>
          </div>
        </div>
      )}

      {!none && (
        <section className="ops-bulk" aria-label={t("ops_bulkLabel")}>
          <div className="ops-bulk-head"><strong>{t("ops_selected", { n: formatNumber(lang, selected.length) })}</strong>
            <Button size="sm" variant="ghost" onClick={() => setSelected([])}>{t("ops_clearSel")}</Button></div>
          <div className="ops-bulk-groups">
            <div className="ops-bulk-group" role="group" aria-label={t("ops_g_move")}>
              <span className="ops-bulk-label">{t("ops_g_move")}</span>
              <Button variant="primary" size="sm" disabled={bulk.busy || !runnable} title={runnable ? undefined : t("ops_runNeedsRole")} onClick={() => void startSelected()}>{t("ops_b_start")}</Button>
            </div>
            <div className="ops-bulk-group" role="group" aria-label={t("ops_g_inspect")}>
              <span className="ops-bulk-label">{t("ops_g_inspect")} <span className="au-note">· {t("ops_inspectNote")}</span></span>
              <Button size="sm" disabled={bulk.busy} onClick={() => void previewRouting()}>{t("ops_b_routing")}</Button>
              <Button size="sm" disabled={bulk.busy} onClick={() => void previewActions()}>{t("ops_b_internalPreview")}</Button>
              <Button size="sm" disabled={bulk.busy} onClick={() => void showLifecycle()}>{t("ops_b_lifecycle")}</Button>
            </div>
            <div className="ops-bulk-group" role="group" aria-label={t("ops_g_run")}>
              <span className="ops-bulk-label">{t("ops_g_run")} <button type="button" className="au-linkbtn" onClick={() => setHelpOpen(true)}>{t("ops_help")}</button></span>
              {!runnable && <span className="au-note"><Icon name="lock" size={14} /> {t("ops_runNeedsRole")}</span>}
              <Button size="sm" disabled={bulk.busy || !runnable} title={runnable ? undefined : t("ops_runNeedsRole")} onClick={askReports}>{t("ops_b_reports")}</Button>
              <Button size="sm" disabled={bulk.busy || !runnable} title={runnable ? undefined : t("ops_runNeedsRole")} onClick={askActions}>{t("ops_b_actions")}</Button>
              <Button size="sm" disabled={bulk.busy || !runnable} title={runnable ? undefined : t("ops_runNeedsRole")} onClick={askAuto}>{t("ops_b_auto")}</Button>
              <Button size="sm" disabled={bulk.busy || !runnable} title={runnable ? undefined : t("ops_runNeedsRole")} onClick={() => void generateAi()}>{t("ops_b_ai")}</Button>
            </div>
            <div className="ops-bulk-group" role="group" aria-label={t("ops_g_export")}>
              <span className="ops-bulk-label">{t("ops_g_export")}</span>
              <Button size="sm" disabled={bulk.busy} onClick={() => void exportZip()}>{t("ops_b_zip")}</Button>
            </div>
          </div>
          {bulk.busy && <p className="au-note" role="status"><span className="au-spinner" aria-hidden="true" /> {t("ops_busy")}</p>}
        </section>
      )}

      {open && <TaskDrawer task={open} onClose={() => setOpenId(null)} onChanged={() => { onChanged(); void list.reload(); if (history !== null) void loadHistory(); }}
        onToast={(m) => toast.push("success", m)} />}

      <ConfirmDialog open={confirm !== null} title={t("ops_c_title")} confirmLabel={bulk.busy ? t("ops_busy") : t("ops_c_run")} cancelLabel={t("cancel")} busy={bulk.busy}
        onConfirm={() => void runConfirmed()} onCancel={() => setConfirm(null)}>
        {confirm?.text}
      </ConfirmDialog>

      <Dialog open={preview !== null} onClose={() => setPreview(null)} title={preview?.title ?? ""} actions={<Button variant="primary" onClick={() => setPreview(null)}>{t("close")}</Button>}>
        {preview && <>
          <p className="au-note">{preview.summary}</p>
          <ul className="ops-results">
            {preview.rows.map((row) => (
              <li key={row.taskId} className={`ops-result ops-result--${row.tone}`}>
                <strong><bdi dir="ltr">#{row.taskId}</bdi>{row.title ? ` — ${row.title}` : ""}</strong>
                {row.fields.length > 0 && <dl className="au-kv">{row.fields.map((f) => <Fragment key={f.label}><dt>{f.label}</dt><dd>{f.value}</dd></Fragment>)}</dl>}
                {row.note && <p dir="auto">{row.note}</p>}
              </li>))}
          </ul>
        </>}
      </Dialog>

      <Dialog open={helpOpen} onClose={() => setHelpOpen(false)} title={t("ops_helpTitle")} actions={<Button variant="primary" onClick={() => setHelpOpen(false)}>{t("close")}</Button>}>
        <p>{t("ops_helpBody1")}</p>
        <pre className="au-pre" dir="ltr">{"ACTION: create_customer\nNAME: Acme Ltd\nEMAIL: sales@acme.example\n\nACTION: update_project\nENTITY_ID: 12\nSTATUS: active"}</pre>
        <p>{t("ops_helpBody2")}</p>
      </Dialog>

      <Drawer open={historyOpen} onClose={() => setHistoryOpen(false)} size="lg" title={t("ops_h_title")} closeLabel={t("ui_closePanel")}
        footer={<Button onClick={() => void loadHistory()} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>}>
        <BizProblem error={historyError} />
        {history === null && !historyError ? <LoadingState label={t("loading")} />
          : history && history.length === 0 ? <EmptyState icon="clock" title={t("ops_h_empty")} />
          : <ul className="ops-history">{(history ?? []).map((item) => (
              <li key={item.id}>
                <strong>{t("ops_h_task", { id: item.task_id })} — {t(historyActionKey(item.action))}</strong>
                <span className="au-note">{item.created_at ? formatDate(lang, item.created_at) : t("ops_h_noTime")}</span>
                <pre className="au-pre" dir="ltr">{JSON.stringify(item.details, null, 2)}</pre>
              </li>))}</ul>}
      </Drawer>
    </div>
  );
}
