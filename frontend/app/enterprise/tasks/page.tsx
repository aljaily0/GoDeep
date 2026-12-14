"use client";
import { useCallback, useRef, useState } from "react";
import { newIdempotencyKey, orgPath } from "../_lib/api-client";
import { formatDate } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import type { Page, Task, TaskCreateIn } from "../_lib/types";
import { Empty, Loading, Notice, PageHeader, PagerFooter, ProblemAlert, RequirePermission, StatusBadge, Table } from "../_lib/ui";
import { usePagedList } from "../_lib/use-paged-list";

const STATUSES = ["pending", "approved", "in_progress", "completed", "rejected"];
const PRIORITIES = ["low", "medium", "high", "urgent"] as const;

function CreateTask({ onCreated }: { onCreated: (t: Task) => void }) {
  const { t, client, orgId, can } = useSession();
  const [title, setTitle] = useState(""); const [description, setDescription] = useState("");
  const [priority, setPriority] = useState<(typeof PRIORITIES)[number]>("medium");
  const [busy, setBusy] = useState(false); const [err, setErr] = useState<Error | null>(null); const [ok, setOk] = useState("");
  // One key per logical submission: kept after a failure so a retry is idempotent; rotated after success or edit.
  const key = useRef<string | null>(null);
  const body: TaskCreateIn = { title: title.trim(), description, priority };
  const lastBody = useRef("");
  async function submit(e: React.FormEvent) {
    e.preventDefault(); if (busy || orgId === null) return;
    const sig = JSON.stringify(body);
    if (!key.current || lastBody.current !== sig) { key.current = newIdempotencyKey(); lastBody.current = sig; }
    setBusy(true); setErr(null); setOk("");
    try {
      const created = await client.post<Task>(orgPath(orgId, "/tasks"), { body, idempotencyKey: key.current });
      setOk(t("created")); setTitle(""); setDescription(""); key.current = null; onCreated(created);
    } catch (e2) { setErr(e2 as Error); } finally { setBusy(false); }
  }
  return (
    <section className="card" aria-labelledby="new-task">
      <h2 id="new-task">{t("newTask")}</h2>
      <p className="muted">{t("idemNote")}</p>
      <form onSubmit={submit}>
        <label>{t("title")}<input value={title} onChange={(e) => setTitle(e.target.value)} required minLength={2} maxLength={240} /></label>
        <label>{t("description")}<textarea value={description} onChange={(e) => setDescription(e.target.value)} maxLength={10000} /></label>
        <label>{t("priority")}<select value={priority} onChange={(e) => setPriority(e.target.value as typeof priority)}>
          {PRIORITIES.map((p) => <option key={p} value={p}>{t(`pr_${p}`)}</option>)}</select></label>
        <button disabled={busy || !can("tasks.create") || title.trim().length < 2} title={can("tasks.create") ? undefined : "tasks.create"}>{busy ? t("creating") : t("create")}</button>
      </form>
      <ProblemAlert error={err} />
      {ok && <Notice>{ok}</Notice>}
    </section>
  );
}

function TasksView() {
  const { t, lang, client, orgId, can } = useSession();
  const [status, setStatus] = useState("");
  const fetchPage = useCallback((cursor: string | null) =>
    client.get<Page<Task>>(orgPath(orgId as number, "/tasks"), { query: { limit: 25, cursor, status } }), [client, orgId, status]);
  const list = usePagedList<Task>(fetchPage, orgId !== null);
  const [busyId, setBusyId] = useState<number | null>(null); const [actErr, setActErr] = useState<Error | null>(null);

  async function transition(task: Task, action: "start" | "complete") {
    setBusyId(task.id); setActErr(null);
    try {
      const updated = await client.post<Task>(orgPath(orgId as number, `/tasks/${task.id}/${action}`));
      list.replace((x) => x.id === task.id, updated);
    } catch (e) { setActErr(e as Error); } finally { setBusyId(null); }
  }

  return (
    <>
      <PageHeader title={t("nav_tasks")}><button type="button" className="button-secondary" onClick={list.reload} disabled={list.loading}>{t("refresh")}</button></PageHeader>
      <p className="muted">{t("taskNote")}</p>
      <CreateTask onCreated={() => void list.reload()} />
      <section className="card" aria-labelledby="task-list">
        <h2 id="task-list">{t("nav_tasks")}</h2>
        <label style={{ maxWidth: 260 }}>{t("status")}
          <select value={status} onChange={(e) => setStatus(e.target.value)}>
            <option value="">{t("allStatuses")}</option>{STATUSES.map((s) => <option key={s} value={s}>{t(`st_${s}`)}</option>)}
          </select></label>
        <ProblemAlert error={list.error} onRetry={list.reload} />
        <ProblemAlert error={actErr} />
        {!list.loaded && list.loading ? <Loading /> : list.loaded && list.items.length === 0 ? <Empty /> : list.items.length > 0 && (
          <Table caption={t("nav_tasks")}>
            <thead><tr><th>#</th><th>{t("title")}</th><th>{t("status")}</th><th>{t("priority")}</th><th>{t("dueAt")}</th><th>{t("createdAt")}</th><th>{t("actions")}</th></tr></thead>
            <tbody>{list.items.map((k) => (
              <tr key={k.id}>
                <td>{k.id}</td><td><strong>{k.title}</strong>{k.description && <div className="muted">{k.description.slice(0, 140)}</div>}</td>
                <td><StatusBadge status={k.status} /></td><td>{t(`pr_${k.priority}`)}</td>
                <td>{formatDate(lang, k.due_at)}</td><td>{formatDate(lang, k.created_at)}</td>
                <td><div className="row">
                  <button type="button" disabled={busyId === k.id || k.status !== "approved" || !can("tasks.update")}
                    title={k.status !== "approved" ? t("startHint") : undefined} onClick={() => transition(k, "start")}>{t("start")}</button>
                  <button type="button" className="button-secondary" disabled={busyId === k.id || k.status !== "in_progress" || !can("tasks.update")}
                    title={k.status !== "in_progress" ? t("completeHint") : undefined} onClick={() => transition(k, "complete")}>{t("complete")}</button>
                </div></td>
              </tr>))}</tbody>
          </Table>)}
        {list.items.length > 0 && <PagerFooter count={list.items.length} next={list.next} loading={list.loading} onMore={list.loadMore} />}
      </section>
    </>
  );
}

export default function TasksPage() {
  return <RequirePermission permission="tasks.read"><TasksView /></RequirePermission>;
}
