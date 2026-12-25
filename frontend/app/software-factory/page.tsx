"use client";
import { useCallback, useMemo, useState } from "react";
import { Badge } from "../_design-system/components/Badge";
import type { Tone } from "../_design-system/components/Badge";
import { Button } from "../_design-system/components/Button";
import { Dialog } from "../_design-system/components/Dialog";
import { Drawer } from "../_design-system/components/Drawer";
import { Input } from "../_design-system/components/Field";
import { Icon } from "../_design-system/components/Icon";
import { EmptyState, LoadingState } from "../_design-system/components/States";
import { useToast } from "../_design-system/components/Toast";
import { companyPath } from "../enterprise/_lib/api-client";
import { BizProblem } from "../enterprise/_lib/biz-ui";
import { CenterHeader, Distribution, SidePanel } from "../enterprise/_centers/CenterShell";
import { awaitingApproval, segments } from "../enterprise/_centers/figures";
import {
  SOFTWARE_PRIORITIES, SOFTWARE_ROLES, SOFTWARE_STATUSES, canBiz, groupInOrder, isValidApprovalNote, newRunRequestId, runsByTask,
  softwareProgress, sortSoftwareTasks, unfinishedDependencies,
} from "../enterprise/_lib/business-logic";
import type { SoftwareProject, SoftwareRun, SoftwareTask } from "../enterprise/_lib/business-logic";
import { Ltr } from "../enterprise/_lib/centre-ui";
import { formatDate, formatNumber } from "../enterprise/_lib/i18n";
import { useSession } from "../enterprise/_lib/session";
import { RequirePermission } from "../enterprise/_lib/ui";
import { useAction } from "../enterprise/_lib/use-action";
import { useAsync } from "../enterprise/_lib/use-async";

interface TestResult { run_id: number; status: string; tests_executed?: boolean; reason?: string; message?: string; stdout?: string; stderr?: string; return_code?: number; recorded_at?: string }
const RUN_PAGE = 100, RUN_CAP = 1000;
const PRIORITY_TONE: Record<string, Tone> = { low: "neutral", medium: "info", high: "warning", critical: "error" };

function SoftwareFactoryView() {
  const { t, lang, client, orgId, can } = useSession();
  const toast = useToast();
  const canRead = canBiz(can, "software", "read"), canManage = canBiz(can, "software", "create");
  const [selectedId, setSelectedId] = useState<number | null>(null);

  const projectsQ = useAsync(useCallback(async () => (await client.get<{ items: SoftwareProject[] }>(companyPath(orgId as number, "/software-projects"))).items ?? [], [client, orgId]), orgId !== null && canRead);
  const projects = projectsQ.data ?? [];
  const project = projects.find((p) => p.id === selectedId) ?? null;

  const workQ = useAsync(useCallback(async () => {
    const base = companyPath(orgId as number, `/software-projects/${selectedId}`);
    const tasks = (await client.get<{ items: SoftwareTask[] }>(`${base}/tasks`)).items ?? [];
    const runs: SoftwareRun[] = [];
    for (let more = true; more && runs.length < RUN_CAP;) {
      const page = await client.get<{ items: SoftwareRun[]; pagination?: { has_more?: boolean } }>(`${base}/runs`, { query: { limit: RUN_PAGE, offset: runs.length } });
      runs.push(...(page.items ?? []));
      more = !!page.pagination?.has_more && (page.items?.length ?? 0) > 0;
    }
    return { projectId: selectedId as number, tasks, runs };
  }, [client, orgId, selectedId]), orgId !== null && canRead && selectedId !== null);
  const work = workQ.data && workQ.data.projectId === selectedId ? workQ.data : null;
  const tasks = work?.tasks ?? [], runs = work?.runs ?? [];

  const [taskId, setTaskId] = useState<number | null>(null);
  const [newProjectOpen, setNewProjectOpen] = useState(false);
  const [newTaskOpen, setNewTaskOpen] = useState(false);
  const [pName, setPName] = useState(""), [pObjective, setPObjective] = useState("");
  const [tTitle, setTTitle] = useState(""), [tDesc, setTDesc] = useState(""), [tPriority, setTPriority] = useState("medium"), [tRole, setTRole] = useState("analyst");
  const [approving, setApproving] = useState<SoftwareRun | null>(null);
  const [note, setNote] = useState("");
  const [results, setResults] = useState<Record<number, TestResult>>({});
  const [loadingResult, setLoadingResult] = useState<number | null>(null);
  const [nameErr, setNameErr] = useState("");
  const createProject = useAction(), createTask = useAction(), plan = useAction(), statusA = useAction(), runA = useAction(), approve = useAction(), testA = useAction();

  const base = (pid: number) => companyPath(orgId as number, `/software-projects/${pid}`);
  const grouped = useMemo(() => groupInOrder(sortSoftwareTasks(tasks), SOFTWARE_STATUSES, (x) => x.status), [tasks]);
  const byTask = useMemo(() => runsByTask(runs), [runs]);
  const progress = useMemo(() => softwareProgress(tasks), [tasks]);
  const task = taskId !== null ? tasks.find((x) => x.id === taskId) ?? null : null;
  const label = (prefix: string, v: string) => { const k = `${prefix}${v}`; const s = t(k); return s === k ? v : s; };

  async function submitProject(e: React.FormEvent) {
    e.preventDefault(); if (createProject.busy || orgId === null) return;
    const name = pName.trim();
    if (name.length < 2) { setNameErr(t("bz_sf_projectNameShort")); return; }
    setNameErr("");
    const p = await createProject.run(() => client.post<SoftwareProject>(companyPath(orgId, "/software-projects"), { body: { name, objective: pObjective.trim(), requirements: [] } }));
    if (p === undefined) return;
    if (!p || !Number.isInteger(Number(p.id))) { toast.push("error", t("bz_requestFailed")); return; }
    toast.push("success", t("bz_sf_projectCreated", { name: p.name || name, id: p.id }));
    setPName(""); setPObjective(""); setNewProjectOpen(false); setSelectedId(p.id); void projectsQ.reload();
  }
  async function submitTask(e: React.FormEvent) {
    e.preventDefault(); if (createTask.busy || selectedId === null) return;
    const ok = await createTask.run(() => client.post(`${base(selectedId)}/tasks`, { body: { title: tTitle, description: tDesc, role: tRole, priority: tPriority } }));
    if (ok === undefined) return;
    setTTitle(""); setTDesc(""); setTPriority("medium"); setNewTaskOpen(false); toast.push("success", t("bz_sf_taskCreated")); void workQ.reload();
  }
  async function generatePlan() {
    if (selectedId === null || plan.busy) return;
    const d = await plan.run(() => client.post<{ items?: unknown[]; message?: string }>(`${base(selectedId)}/plan`));
    if (d === undefined) return;
    toast.push("success", `${d?.message || t("bz_sf_planDone")} ${t("bz_sf_planCount", { n: (d?.items ?? []).length })}`); void workQ.reload();
  }
  async function setStatus(x: SoftwareTask, status: string) {
    if (selectedId === null || statusA.busy || status === x.status) return;
    const ok = await statusA.run(() => client.patch(`${base(selectedId)}/tasks/${x.id}`, { body: { status } }));
    if (ok !== undefined) void workQ.reload();
  }
  async function requestRun(x: SoftwareTask) {
    if (selectedId === null || runA.busy) return;
    const d = await runA.run(() => client.post<{ id: number }>(`${base(selectedId)}/tasks/${x.id}/runs`, { body: { request_id: newRunRequestId() } }));
    if (d === undefined) return;
    toast.push("success", t("bz_sf_runRequested", { id: d?.id ?? "" })); void workQ.reload();
  }
  async function submitApproval(e: React.FormEvent) {
    e.preventDefault(); if (!approving || selectedId === null || approve.busy || !isValidApprovalNote(note)) return;
    const run = approving;
    const d = await approve.run(() => client.post<{ message?: string }>(`${base(selectedId)}/runs/${run.id}/approve`, { body: { approval_note: note } }));
    if (d === undefined) return;
    toast.push("success", d?.message || t("bz_sf_approved")); setApproving(null); setNote(""); void workQ.reload();
  }
  async function loadResult(run: SoftwareRun) {
    if (selectedId === null) return;
    setLoadingResult(run.id);
    const d = await testA.run(() => client.get<TestResult>(`${base(selectedId)}/runs/${run.id}/test-result`));
    setLoadingResult(null);
    if (d !== undefined) setResults((old) => ({ ...old, [run.id]: d }));
  }

  const laneTone = (s: string) => (s === "done" ? "success" : s === "blocked" ? "error" : s === "in_progress" ? "info" : "neutral");
  const card = (x: SoftwareTask) => {
    const waiting = x.status === "done" ? [] : unfinishedDependencies(x, tasks);
    const rs = byTask.get(x.id) ?? [];
    return (
      <button key={x.id} type="button" className="bz-card" aria-haspopup="dialog" aria-label={t("bz_openRecord", { name: x.title })} onClick={() => { setTaskId(x.id); statusA.clear(); runA.clear(); approve.clear(); testA.clear(); }}>
        <span className="bz-card-title">{x.title}</span>
        <span className="bz-card-meta"><Badge tone={PRIORITY_TONE[x.priority] ?? "neutral"}>{label("bz_sf_pr_", x.priority)}</Badge><span>{label("bz_sf_role_", x.role)}</span><bdi dir="ltr">#{x.id}</bdi></span>
        {waiting.length > 0 && <span className="bz-card-wait"><Icon name="lock" size={12} /> {t("bz_sf_waiting", { ids: waiting.map((i) => `\u2066#${i}\u2069`).join(lang === "ar" ? "\u060C " : ", ") })}</span>}
        {rs.length > 0 && <span className="au-note">{t("bz_sf_runs")}: {formatNumber(lang, rs.length)}{rs.some((r) => r.status === "awaiting_approval") ? ` · ${label("bz_sf_runst_", "awaiting_approval")}` : ""}</span>}
      </button>
    );
  };

  const taskRuns = task ? byTask.get(task.id) ?? [] : [];
  const waitingRuns = awaitingApproval(runs);
  const num = (n: number) => formatNumber(lang, n);
  if (!canRead) return <div className="ent-alert ent-alert-info" role="note">{t("noPermission")} (<code>software.read</code>)</div>;
  return (
    <>
      <CenterHeader title={t("nav_software_factory")} purpose={t("bz_sf_sub")} figuresLabel={t("CT_figures")}
        figures={[
          { id: "projects", label: t("bz_sf_projects"), value: projectsQ.data === null ? "—" : num(projects.length) },
          ...(project && work ? [
            { id: "done", label: t("bz_sf_st_done"), value: `${num(progress.done)} / ${num(progress.total)}`, foot: project.name, tone: "success" as const },
            { id: "blocked", label: t("bz_sf_st_blocked"), value: num(tasks.filter((x) => x.status === "blocked").length), tone: "warning" as const },
            { id: "gate", label: t("CT_sf_awaiting"), value: num(waitingRuns.length), tone: waitingRuns.length > 0 ? ("warning" as const) : undefined },
          ] : []),
        ]}>
        <Button onClick={() => { void projectsQ.reload(); if (selectedId !== null) void workQ.reload(); }} loading={(projectsQ.status === "loading" && projectsQ.data !== null) || (workQ.status === "loading" && workQ.data !== null)} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
        {canManage && <Button variant="primary" icon={<Icon name="plus" size={16} />} onClick={() => { setNewProjectOpen(true); createProject.clear(); setNameErr(""); }}>{t("bz_sf_newProject")}</Button>}
      </CenterHeader>
      <div className="au-banner au-banner--info" role="note"><Icon name="shield" size={18} /><div><strong>{t("bz_sf_gateTitle")}</strong><small>{t("bz_sf_gateBody")}</small></div></div>
      {!canManage && <p className="au-note" style={{ marginTop: 8 }}><Icon name="lock" size={14} /> {t("bz_sf_viewOnly")}</p>}

      <BizProblem error={projectsQ.error} onRetry={() => void projectsQ.reload()} />
      <div className="bz-sf">
        <aside className="bz-sf-list" aria-label={t("bz_sf_projects")}>
          <h2 className="au-section-title">{t("bz_sf_projects")}<small>{formatNumber(lang, projects.length)}</small></h2>
          {projectsQ.status === "loading" && projectsQ.data === null ? <LoadingState label={t("loading")} />
            : projects.length === 0 && projectsQ.status === "ready" ? <EmptyState icon="factory" title={t("bz_sf_noProjects")} />
            : <ul>{projects.map((p) => (
              <li key={p.id}><button type="button" className={`bz-sf-item${p.id === selectedId ? " is-active" : ""}`} aria-pressed={p.id === selectedId} onClick={() => { setSelectedId(p.id); setTaskId(null); }}>
                <span className="bz-card-title">{p.name}</span>
                <span className="bz-card-meta"><Badge tone="neutral">{label("bz_sf_pst_", p.status)}</Badge><span>{formatDate(lang, p.updated_at)}</span></span>
              </button></li>))}</ul>}
          {projects.length >= 100 && <p className="au-note">{t("bz_sf_projectsCap")}</p>}
        </aside>

        <section className="bz-sf-work" aria-live="polite">
          {!project ? <EmptyState icon="factory" title={t("bz_sf_pick")} /> : (
            <>
              <header className="bz-sf-head">
                <div>
                  <h2>{project.name}</h2>
                  <p className="au-pagehead-desc">{project.objective || t("bz_sf_noObjective")}</p>
                  {project.requirements.length > 0 && <div className="bz-reqs" aria-label={t("bz_sf_requirements")}>{project.requirements.map((r, i) => <span key={i} className="au-chip-static">{r}</span>)}</div>}
                </div>
                {canManage && <div className="au-inline">
                  <Button onClick={() => void generatePlan()} loading={plan.busy} icon={<Icon name="evolution" size={16} />}>{t("bz_sf_genPlan")}</Button>
                  <Button variant="primary" onClick={() => { setNewTaskOpen(true); createTask.clear(); }} icon={<Icon name="plus" size={16} />}>{t("bz_sf_newTask")}</Button>
                </div>}
              </header>
              {canManage && <p className="au-note">{t("bz_sf_genPlanNote")}</p>}
              <BizProblem error={plan.error ?? workQ.error} onRetry={() => void workQ.reload()} />
              {work === null ? <LoadingState label={t("loading")} />
                : tasks.length === 0 ? <EmptyState icon="tasks" title={t("bz_sf_noTasks")} />
                : (
                  <>
                    <div className="bz-progress" role="group" aria-label={t("bz_sf_progress", { done: progress.done, total: progress.total })}>
                      <div className="cc-bar"><span style={{ width: `${progress.pct}%` }} /></div>
                      <span className="au-note">{t("bz_sf_progress", { done: formatNumber(lang, progress.done), total: formatNumber(lang, progress.total) })} · {tasks.length >= 200 ? t("bz_sf_tasksCap") : ""}</span>
                    </div>
                    <Distribution segments={segments(SOFTWARE_STATUSES, tasks.map((x) => x.status))} label={t("CT_sf_pipeline")} name={(k) => t(`bz_sf_st_${k}`)} />
                    <SidePanel id="ct-sf-gate" title={t("CT_sf_queue")} hint={t("CT_sf_queueHint")}>
                      {waitingRuns.length === 0 ? <p className="au-note">{t("CT_sf_queueEmpty")}</p> : (
                        <ul className="ct-list">{waitingRuns.map((r) => (
                          <li key={r.id}><button type="button" className="au-linkbtn" aria-haspopup="dialog" onClick={() => { setTaskId(r.task_id); statusA.clear(); runA.clear(); approve.clear(); testA.clear(); }}>{t("bz_sf_runN", { id: r.id })} — {tasks.find((x) => x.id === r.task_id)?.title ?? `#${r.task_id}`}</button>
                            <span className="au-note">{formatDate(lang, r.created_at)}</span></li>))}</ul>)}
                    </SidePanel>
                    <div className="bz-sfboard" role="list" aria-label={t("bz_sf_tasksTitle")}>
                      {grouped.groups.map(({ key, items }) => (
                        <section key={key} className={`bz-lane bz-lane--${laneTone(key)}`} role="listitem" aria-labelledby={`sf-lane-${key}`}>
                          <h3 className="bz-lane-head" id={`sf-lane-${key}`}><span>{t(`bz_sf_st_${key}`)}</span><span className="au-tab-count">{items.length}</span></h3>
                          <div className="bz-lane-body">{items.length === 0 ? <p className="tk-empty">{t("bz_sf_laneEmpty")}</p> : items.map(card)}</div>
                        </section>))}
                      {grouped.other.length > 0 && <section className="bz-lane" role="listitem" aria-labelledby="sf-lane-other"><h3 className="bz-lane-head" id="sf-lane-other"><span>{t("bz_cu_other")}</span><span className="au-tab-count">{grouped.other.length}</span></h3><div className="bz-lane-body">{grouped.other.map(card)}</div></section>}
                    </div>
                  </>
                )}
            </>
          )}
        </section>
      </div>

      {task && (
        <Drawer open onClose={() => setTaskId(null)} size="lg" title={task.title} closeLabel={t("ui_closePanel")}
          subtitle={<><Badge tone={PRIORITY_TONE[task.priority] ?? "neutral"}>{label("bz_sf_pr_", task.priority)}</Badge><span>{t(`bz_sf_st_${task.status}`) === `bz_sf_st_${task.status}` ? task.status : t(`bz_sf_st_${task.status}`)}</span><bdi dir="ltr">#{task.id}</bdi></>}
          footer={canManage ? <Button variant="primary" loading={runA.busy} onClick={() => void requestRun(task)}>{t("bz_sf_requestRun")}</Button> : undefined}>
          <BizProblem error={statusA.error ?? runA.error ?? approve.error ?? testA.error} />
          {task.description && <section className="au-block" aria-labelledby="sf-desc"><h3 id="sf-desc">{t("description")}</h3><p style={{ margin: 0, whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{task.description}</p></section>}
          <dl className="au-kv">
            <dt>{t("bz_sf_taskRole")}</dt><dd>{label("bz_sf_role_", task.role)}</dd>
            <dt>{t("bz_sf_deps")}</dt>
            <dd>{task.dependencies.length === 0 ? t("bz_sf_depsNone") : <ul className="bz-deps">{task.dependencies.map((id) => {
              const dep = tasks.find((x) => x.id === id);
              return <li key={id}><bdi dir="ltr">#{id}</bdi> {dep ? <>{dep.title} <Badge tone={dep.status === "done" ? "success" : "warning"}>{label("bz_sf_st_", dep.status)}</Badge></> : null}</li>;
            })}</ul>}<p className="au-note">{t("bz_sf_depsHint")}</p></dd>
            <dt>{t("createdAt")}</dt><dd>{formatDate(lang, task.created_at)}</dd>
            <dt>{t("bz_sf_updatedAt")}</dt><dd>{formatDate(lang, task.updated_at)}</dd>
          </dl>
          {canManage && (
            <div className="au-field"><label htmlFor="sf-status">{t("bz_sf_changeStatus")}</label>
              <select id="sf-status" className="au-select au-select--field" value={task.status} disabled={statusA.busy} onChange={(e) => void setStatus(task, e.target.value)}>
                {SOFTWARE_STATUSES.map((s) => <option key={s} value={s}>{t(`bz_sf_st_${s}`)}</option>)}</select></div>)}
          <section aria-labelledby="sf-runs">
            <h3 className="au-section-title" id="sf-runs">{t("bz_sf_runs")}<small>{formatNumber(lang, taskRuns.length)}</small></h3>
            {taskRuns.length === 0 ? <p className="au-note">{t("bz_sf_noRuns")}</p> : (
              <ul className="bz-runs">{taskRuns.map((r) => (
                <li key={r.id} className="bz-run">
                  <div className="bz-run-head"><strong>{t("bz_sf_runN", { id: r.id })}</strong><Badge tone={r.status === "awaiting_approval" ? "warning" : "info"}>{label("bz_sf_runst_", r.status)}</Badge><span className="au-note">{formatDate(lang, r.created_at)}</span></div>
                  {r.approval_note && <p className="au-note">{r.approval_note}</p>}
                  <div className="au-inline">
                    {canManage && r.status === "awaiting_approval" && <Button size="sm" variant="primary" onClick={() => { setApproving(r); setNote(""); approve.clear(); }}>{t("bz_sf_approve")}</Button>}
                    <Button size="sm" onClick={() => void loadResult(r)} loading={loadingResult === r.id}>{loadingResult === r.id ? t("bz_sf_loadingTest") : t("bz_sf_showTest")}</Button>
                  </div>
                  {results[r.id] && (
                    <div className="au-block" role="status">
                      <h3>{t("bz_sf_testResult")}: <bdi dir="ltr">{results[r.id].status}</bdi></h3>
                      <p>{results[r.id].tests_executed ? t("bz_sf_testRan") : t("bz_sf_testNotRan")}</p>
                      {results[r.id].message && <p>{results[r.id].message}</p>}
                      {results[r.id].reason && <p>{t("bz_sf_reason")}: {results[r.id].reason}</p>}
                      {results[r.id].return_code !== undefined && <p>{t("bz_sf_exitCode")}: <bdi dir="ltr">{results[r.id].return_code}</bdi></p>}
                      {results[r.id].stdout && <details><summary>{t("bz_sf_stdout")}</summary><pre className="au-pre" dir="ltr">{results[r.id].stdout}</pre></details>}
                      {results[r.id].stderr && <details><summary>{t("bz_sf_stderr")}</summary><pre className="au-pre" dir="ltr">{results[r.id].stderr}</pre></details>}
                    </div>)}
                </li>))}</ul>)}
          </section>
        </Drawer>
      )}

      <Drawer open={newProjectOpen} onClose={() => setNewProjectOpen(false)} title={t("bz_sf_newProject")} closeLabel={t("ui_closePanel")}
        footer={<><Button onClick={() => setNewProjectOpen(false)}>{t("cancel")}</Button>
          <Button variant="primary" type="submit" form="sf-proj-form" loading={createProject.busy} disabled={pName.trim().length < 2}>{createProject.busy ? t("creating") : t("create")}</Button></>}>
        <form id="sf-proj-form" onSubmit={submitProject} className="au-stack">
          <Input label={t("bz_sf_projName")} value={pName} onChange={(e) => setPName(e.target.value)} required minLength={2} maxLength={200} error={nameErr || undefined} hint={t("bz_minTwo")} />
          <div className="au-field"><label htmlFor="sf-obj">{t("bz_sf_objective")}</label><textarea id="sf-obj" className="au-textarea" value={pObjective} onChange={(e) => setPObjective(e.target.value)} maxLength={10000} /></div>
          <BizProblem error={createProject.error} />
        </form>
      </Drawer>

      <Drawer open={newTaskOpen} onClose={() => setNewTaskOpen(false)} title={t("bz_sf_newTask")} closeLabel={t("ui_closePanel")}
        footer={<><Button onClick={() => setNewTaskOpen(false)}>{t("cancel")}</Button>
          <Button variant="primary" type="submit" form="sf-task-form" loading={createTask.busy} disabled={tTitle.trim().length < 2}>{createTask.busy ? t("creating") : t("create")}</Button></>}>
        <form id="sf-task-form" onSubmit={submitTask} className="au-stack">
          <Input label={t("bz_sf_taskTitle")} value={tTitle} onChange={(e) => setTTitle(e.target.value)} required minLength={2} maxLength={240} hint={t("bz_minTwo")} />
          <div className="au-field"><label htmlFor="sf-tdesc">{t("bz_sf_taskDesc")}</label><textarea id="sf-tdesc" className="au-textarea" value={tDesc} onChange={(e) => setTDesc(e.target.value)} maxLength={10000} /></div>
          <div className="au-field"><label htmlFor="sf-tpri">{t("bz_sf_taskPriority")}</label>
            <select id="sf-tpri" className="au-select au-select--field" value={tPriority} onChange={(e) => setTPriority(e.target.value)}>{SOFTWARE_PRIORITIES.map((p) => <option key={p} value={p}>{t(`bz_sf_pr_${p}`)}</option>)}</select></div>
          <div className="au-field"><label htmlFor="sf-trole">{t("bz_sf_taskRole")}</label>
            <select id="sf-trole" className="au-select au-select--field" value={tRole} onChange={(e) => setTRole(e.target.value)}>{SOFTWARE_ROLES.map((p) => <option key={p} value={p}>{t(`bz_sf_role_${p}`)}</option>)}</select></div>
          <p className="au-note">{t("bz_sf_genPlanNote")}</p>
          <BizProblem error={createTask.error} />
        </form>
      </Drawer>

      <Dialog open={approving !== null} onClose={() => setApproving(null)} title={approving ? t("bz_sf_approveTitle", { id: approving.id }) : ""}
        actions={<><Button onClick={() => setApproving(null)} disabled={approve.busy}>{t("cancel")}</Button>
          <Button variant="primary" type="submit" form="sf-approve-form" loading={approve.busy} disabled={!isValidApprovalNote(note)}>{t("bz_sf_approve")}</Button></>}>
        <form id="sf-approve-form" onSubmit={submitApproval} className="au-stack">
          <p>{t("bz_sf_approveBody")}</p>
          <div className="au-field"><label htmlFor="sf-note">{t("bz_sf_approveNote")}</label>
            <textarea id="sf-note" className="au-textarea" value={note} onChange={(e) => setNote(e.target.value)} maxLength={1000} required minLength={5} />
            <span className="au-field-hint">{t("bz_sf_approveMin")}</span></div>
          <BizProblem error={approve.error} />
        </form>
      </Dialog>
    </>
  );
}

export default function SoftwareFactoryPage() {
  return <RequirePermission permission="projects.read"><SoftwareFactoryView /></RequirePermission>;
}
