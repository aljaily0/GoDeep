"use client";
import { useCallback, useMemo, useState } from "react";
import { Button } from "../../_design-system/components/Button";
import { Drawer } from "../../_design-system/components/Drawer";
import { FilterBar, FilterChips, FilterSearch } from "../../_design-system/components/FilterBar";
import { Input } from "../../_design-system/components/Field";
import { Icon } from "../../_design-system/components/Icon";
import { EmptyState, LoadingState } from "../../_design-system/components/States";
import { useToast } from "../../_design-system/components/Toast";
import { orgPath } from "../_lib/api-client";
import { ListFooter, Ltr, StatusTag, UserRef } from "../_lib/centre-ui";
import { formatDate } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import { NO_TASK_FILTERS, PATH, countByStatus, filterTasks, groupByLane, isOverdue, nextAction, pathIndex, sortTasks } from "../_lib/tasks-logic";
import type { TaskFilters } from "../_lib/tasks-logic";
import type { Page, Task, TaskCreateIn } from "../_lib/types";
import { PageHeader, ProblemAlert, RequirePermission } from "../_lib/ui";
import { useAutoLoad } from "../_lib/use-autoload";
import { useIdempotencyKey } from "../_lib/use-idem";
import { useNow } from "../_lib/use-now";
import { usePagedList } from "../_lib/use-paged-list";

const STATUSES = ["pending", "approved", "in_progress", "completed", "rejected"];
const PRIORITIES = ["low", "medium", "high", "urgent"] as const;
const PAGE = 100, CAP = 400;

/** Create-task form state + submit. Lives in the page so the idempotency key survives closing the drawer. */
function useCreateTask(onCreated: () => void) {
  const { t, client, orgId } = useSession();
  const toast = useToast();
  const idem = useIdempotencyKey();
  const [title, setTitle] = useState(""); const [description, setDescription] = useState("");
  const [priority, setPriority] = useState<(typeof PRIORITIES)[number]>("medium");
  const [busy, setBusy] = useState(false); const [err, setErr] = useState<Error | null>(null);
  async function submit(e: React.FormEvent) {
    e.preventDefault(); if (busy || orgId === null) return;
    const body: TaskCreateIn = { title: title.trim(), description, priority };
    const key = idem.keyFor(body);
    setBusy(true); setErr(null);
    try {
      await client.post<Task>(orgPath(orgId, "/tasks"), { body, idempotencyKey: key });
      toast.push("success", t("created")); setTitle(""); setDescription(""); idem.reset(); onCreated();
    } catch (e2) { setErr(e2 as Error); } finally { setBusy(false); }
  }
  return { title, setTitle, description, setDescription, priority, setPriority, busy, err, submit };
}

function Row({ label, children }: { label: string; children: React.ReactNode }) { return <><dt>{label}</dt><dd>{children}</dd></>; }

function TasksView() {
  const { t, lang, client, orgId, me, can } = useSession();
  const toast = useToast();
  const now = useNow();
  const [status, setStatus] = useState("");
  const fetchPage = useCallback((cursor: string | null) =>
    client.get<Page<Task>>(orgPath(orgId as number, "/tasks"), { query: { limit: PAGE, cursor, status } }), [client, orgId, status]);
  const list = usePagedList<Task>(fetchPage, orgId !== null);
  useAutoLoad(list, CAP);

  const [view, setView] = useState<"board" | "list">("board");
  const [f, setF] = useState<TaskFilters>(NO_TASK_FILTERS);
  const [openId, setOpenId] = useState<number | null>(null);
  const [newOpen, setNewOpen] = useState(false);
  const [busyId, setBusyId] = useState<number | null>(null); const [actErr, setActErr] = useState<Error | null>(null);
  const form = useCreateTask(() => { setNewOpen(false); void list.reload(); });

  async function transition(task: Task, action: "start" | "complete") {
    setBusyId(task.id); setActErr(null);
    try {
      const updated = await client.post<Task>(orgPath(orgId as number, `/tasks/${task.id}/${action}`));
      list.replace((x) => x.id === task.id, updated);
      toast.push("success", action === "start" ? t("tk_started") : t("tk_completedDone"));
    } catch (e) { setActErr(e as Error); } finally { setBusyId(null); }
  }

  const shown = useMemo(() => filterTasks(list.items, f, me?.id ?? null, now), [list.items, f, me, now]);
  const board = useMemo(() => groupByLane(shown), [shown]);
  const counts = useMemo(() => countByStatus(list.items), [list.items]);
  const selected = openId !== null ? list.items.find((x) => x.id === openId) ?? null : null;
  const overdueCount = useMemo(() => list.items.filter((x) => isOverdue(x, now)).length, [list.items, now]);
  const filtered = status !== "" || f.priority !== "" || f.query.trim() !== "" || f.overdueOnly || f.mineOnly;
  const clear = () => { setStatus(""); setF(NO_TASK_FILTERS); };

  // The same gating the original page used: status decides which transition exists, tasks.update decides who may press it.
  const actionButton = (k: Task, size: "sm" | "md", primary = true) => {
    const a = nextAction(k);
    if (!a) return null;
    return (
      <Button size={size} variant={primary ? "primary" : "secondary"} loading={busyId === k.id} disabled={busyId === k.id || !can("tasks.update")}
        title={!can("tasks.update") ? "tasks.update" : undefined} onClick={() => void transition(k, a)}>{a === "start" ? t("start") : t("complete")}</Button>
    );
  };

  const meta = (k: Task) => (
    <span className="tk-card-meta">
      <bdi dir="ltr">#{k.id}</bdi>
      <span className={`tk-pri tk-pri--${k.priority}`}>{t(`pr_${k.priority}`)}</span>
      {k.due_at && <span className={isOverdue(k, now) ? "tk-overdue" : undefined}>{isOverdue(k, now) ? `${t("tk_overdue")} · ` : ""}{formatDate(lang, k.due_at)}</span>}
      {k.assigned_to !== null && <span><UserRef id={k.assigned_to} meId={me?.id ?? null} /></span>}
    </span>
  );

  const lanesShown = board.lanes.filter((l) => status === "" || l.lane === status);

  return (
    <>
      <PageHeader title={t("nav_tasks")} description={t("tk_subtitle")}>
        <div className="au-inline tk-viewtoggle" role="group" aria-label={t("tk_viewLabel")}>
          <button type="button" className="au-chip" aria-pressed={view === "board"} onClick={() => setView("board")}><Icon name="columns" size={14} />{t("tk_viewBoard")}</button>
          <button type="button" className="au-chip" aria-pressed={view === "list"} onClick={() => setView("list")}><Icon name="list" size={14} />{t("tk_viewList")}</button>
        </div>
        <Button onClick={() => void list.reload()} loading={list.loading && list.loaded} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
        <Button variant="primary" icon={<Icon name="plus" size={16} />} onClick={() => setNewOpen(true)}>{t("tk_new")}</Button>
      </PageHeader>

      <FilterBar label={t("ui_filters")} summary={list.loaded ? <>{t("ui_showing", { n: shown.length, m: list.items.length })} · {t("tk_serverFilterNote")}</> : undefined}
        actions={filtered ? <Button size="sm" variant="ghost" onClick={clear}>{t("ui_clear")}</Button> : undefined}>
        <div className="au-filter">
          <FilterChips label={t("status")} value={status} onChange={setStatus} allLabel={{ value: "", label: t("allStatuses") }}
            options={STATUSES.map((s) => ({ value: s, label: t(`st_${s}`), count: status === "" ? counts[s] ?? 0 : undefined }))} />
        </div>
        <div className="au-filter"><label htmlFor="tk-pri">{t("priority")}</label>
          <select id="tk-pri" className="au-select au-select--field" value={f.priority} onChange={(e) => setF((p) => ({ ...p, priority: e.target.value }))}>
            <option value="">{t("ui_all")}</option>{PRIORITIES.map((p) => <option key={p} value={p}>{t(`pr_${p}`)}</option>)}</select></div>
        <FilterSearch label={t("tk_search")} value={f.query} onChange={(v) => setF((p) => ({ ...p, query: v }))} placeholder={t("ui_searchPh")} />
        <div className="au-inline">
          <button type="button" className="au-chip" aria-pressed={f.overdueOnly} onClick={() => setF((p) => ({ ...p, overdueOnly: !p.overdueOnly }))}>{t("tk_overdueOnly")}<span className="au-chip-count">{overdueCount}</span></button>
          <button type="button" className="au-chip" aria-pressed={f.mineOnly} onClick={() => setF((p) => ({ ...p, mineOnly: !p.mineOnly }))}>{t("tk_mineOnly")}</button>
        </div>
      </FilterBar>

      <ProblemAlert error={list.error} onRetry={() => void list.reload()} />
      <ProblemAlert error={actErr} />
      {!list.loaded && list.loading ? <LoadingState label={t("loading")} />
        : list.loaded && list.items.length === 0 ? <EmptyState icon="tasks" title={t("empty")} />
        : list.loaded && shown.length === 0 ? <EmptyState icon="filter" title={t("ap_emptyFiltered")} action={<Button size="sm" onClick={clear}>{t("ui_clear")}</Button>} />
        : list.loaded && view === "board" ? (
          <div className="tk-board" role="list" aria-label={t("nav_tasks")}>
            {lanesShown.map(({ lane, items }) => (
              <section key={lane} className={`tk-lane tk-lane--${lane}`} role="listitem" aria-labelledby={`lane-${lane}`}>
                <h2 className="tk-lane-head" id={`lane-${lane}`}><span>{t(`st_${lane}`)}</span><span className="au-tab-count">{items.length}</span></h2>
                <div className="tk-lane-body">
                  {items.length === 0 ? <p className="tk-empty">{t("tk_laneEmpty")}</p> : items.map((k) => (
                    <div key={k.id} className="tk-card">
                      <button type="button" className="tk-card-main" aria-haspopup="dialog" onClick={() => setOpenId(k.id)}>
                        <span className="tk-card-title">{k.title}</span>
                        {meta(k)}
                      </button>
                      {nextAction(k) && <div className="tk-card-actions">{actionButton(k, "sm")}</div>}
                    </div>))}
                </div>
              </section>))}
            {board.other.length > 0 && (
              <section className="tk-lane" role="listitem" aria-labelledby="lane-other">
                <h2 className="tk-lane-head" id="lane-other"><span>{t("tk_otherStatus")}</span><span className="au-tab-count">{board.other.length}</span></h2>
                <div className="tk-lane-body">{board.other.map((k) => (
                  <div key={k.id} className="tk-card"><button type="button" className="tk-card-main" onClick={() => setOpenId(k.id)}><span className="tk-card-title">{k.title}</span>{meta(k)}<StatusTag status={k.status} /></button></div>))}</div>
              </section>)}
          </div>
        ) : list.loaded && (
          <div className="au-table-wrap" role="region" aria-label={t("nav_tasks")} tabIndex={0}>
            <table className="au-table au-table--stack">
              <caption className="au-sr-only">{t("nav_tasks")}</caption>
              <thead><tr><th scope="col">#</th><th scope="col">{t("title")}</th><th scope="col">{t("status")}</th><th scope="col">{t("priority")}</th><th scope="col">{t("dueAt")}</th><th scope="col">{t("createdAt")}</th><th scope="col">{t("actions")}</th></tr></thead>
              <tbody>{sortTasks(shown).map((k) => (
                <tr key={k.id}>
                  <td data-label="#"><span className="au-cell-label">#</span><bdi dir="ltr">{k.id}</bdi></td>
                  <td><button type="button" className="au-linkbtn" aria-haspopup="dialog" onClick={() => setOpenId(k.id)}>{k.title}</button>{k.description && <div className="muted">{k.description.slice(0, 140)}</div>}</td>
                  <td><span className="au-cell-label">{t("status")}</span><StatusTag status={k.status} /></td>
                  <td><span className="au-cell-label">{t("priority")}</span><span className={`tk-pri tk-pri--${k.priority}`}>{t(`pr_${k.priority}`)}</span></td>
                  <td><span className="au-cell-label">{t("dueAt")}</span><span className={isOverdue(k, now) ? "tk-overdue" : undefined}>{formatDate(lang, k.due_at)}</span></td>
                  <td><span className="au-cell-label">{t("createdAt")}</span>{formatDate(lang, k.created_at)}</td>
                  <td><span className="au-cell-label">{t("actions")}</span><span className="au-inline">{actionButton(k, "sm")}<Button size="sm" variant="ghost" onClick={() => setOpenId(k.id)}>{t("view")}</Button></span></td>
                </tr>))}</tbody>
            </table>
          </div>
        )}
      {list.items.length > 0 && <ListFooter shown={shown.length} total={list.items.length} next={list.next} loading={list.loading} onMore={list.loadMore}
        note={list.next && list.items.length >= CAP ? t("tk_moreOnServer", { n: list.items.length }) : undefined} />}

      {selected && (
        <Drawer open onClose={() => setOpenId(null)} size="lg" title={selected.title} closeLabel={t("ui_closePanel")}
          subtitle={<><StatusTag status={selected.status} /><span className={`tk-pri tk-pri--${selected.priority}`}>{t(`pr_${selected.priority}`)}</span><bdi dir="ltr">#{selected.id}</bdi>{isOverdue(selected, now) && <span className="tk-overdue">{t("tk_overdue")}</span>}</>}
          footer={nextAction(selected) ? actionButton(selected, "md") : undefined}>
          <ProblemAlert error={actErr} />
          <section className="au-block" aria-labelledby="tk-prog">
            <h3 id="tk-prog">{t("tk_progress")}</h3>
            {selected.status === "rejected" ? <p className="au-note">{t("tk_rejectedNote")}</p> : (
              <ol className="tk-steps">{PATH.map((p, i) => {
                const cur = pathIndex(selected.status);
                return <li key={p} className={i < cur ? "is-done" : i === cur ? "is-current" : ""} aria-current={i === cur ? "step" : undefined}>{t(`st_${p}`)}</li>;
              })}</ol>)}
            {selected.status === "pending" && <p className="au-note" style={{ marginTop: 8 }}>{t("taskNote")}</p>}
            {!nextAction(selected) && selected.status !== "pending" && selected.status !== "rejected" && <p className="au-note" style={{ marginTop: 8 }}>{t("tk_noTransition")}</p>}
            {nextAction(selected) && !can("tasks.update") && <p className="au-note" style={{ marginTop: 8 }}><Icon name="lock" size={14} /> {t("tk_noRight")}</p>}
          </section>
          {selected.description && <section className="au-block" aria-labelledby="tk-desc"><h3 id="tk-desc">{t("description")}</h3><p style={{ margin: 0, whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{selected.description}</p></section>}
          <dl className="au-kv">
            <Row label={t("priority")}>{t(`pr_${selected.priority}`)}</Row>
            <Row label={t("tk_due")}>{selected.due_at ? formatDate(lang, selected.due_at) : t("tk_noDue")}</Row>
            <Row label={t("tk_assignee")}>{selected.assigned_to === null ? t("tk_unassigned") : <UserRef id={selected.assigned_to} meId={me?.id ?? null} />}</Row>
            <Row label={t("tk_creator")}>{selected.created_by === null ? "—" : <UserRef id={selected.created_by} meId={me?.id ?? null} />}</Row>
            <Row label={t("createdAt")}>{formatDate(lang, selected.created_at)}</Row>
            <Row label={t("tk_updatedAt")}>{formatDate(lang, selected.updated_at)}</Row>
            <Row label="ID"><Ltr mono>{selected.id}</Ltr></Row>
          </dl>
        </Drawer>
      )}

      <Drawer open={newOpen} onClose={() => setNewOpen(false)} title={t("newTask")} closeLabel={t("ui_closePanel")}
        footer={<>
          <Button onClick={() => setNewOpen(false)}>{t("cancel")}</Button>
          <Button variant="primary" type="submit" form="tk-new-form" loading={form.busy} disabled={!can("tasks.create") || form.title.trim().length < 2} title={can("tasks.create") ? undefined : "tasks.create"}>{form.busy ? t("creating") : t("create")}</Button>
        </>}>
        <p className="au-note">{t("idemNote")}</p>
        <form id="tk-new-form" onSubmit={form.submit} className="au-stack">
          <Input label={t("title")} hint={t("tk_titleHint")} value={form.title} onChange={(e) => form.setTitle(e.target.value)} required minLength={2} maxLength={240} />
          <div className="au-field"><label htmlFor="tk-desc-in">{t("description")}</label>
            <textarea id="tk-desc-in" className="au-textarea" value={form.description} onChange={(e) => form.setDescription(e.target.value)} maxLength={10000} /></div>
          <div className="au-field"><label htmlFor="tk-pri-in">{t("priority")}</label>
            <select id="tk-pri-in" className="au-select au-select--field" value={form.priority} onChange={(e) => form.setPriority(e.target.value as (typeof PRIORITIES)[number])}>
              {PRIORITIES.map((p) => <option key={p} value={p}>{t(`pr_${p}`)}</option>)}</select></div>
        </form>
        <ProblemAlert error={form.err} />
      </Drawer>
    </>
  );
}

export default function TasksPage() {
  return <RequirePermission permission="tasks.read"><TasksView /></RequirePermission>;
}
