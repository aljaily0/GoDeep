"use client";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Badge } from "../_design-system/components/Badge";
import type { Tone } from "../_design-system/components/Badge";
import { Button } from "../_design-system/components/Button";
import { ConfirmDialog } from "../_design-system/components/ConfirmDialog";
import { Drawer } from "../_design-system/components/Drawer";
import { Input } from "../_design-system/components/Field";
import { FilterBar, FilterChips, FilterSearch } from "../_design-system/components/FilterBar";
import { Icon } from "../_design-system/components/Icon";
import { EmptyState, LoadingState } from "../_design-system/components/States";
import { useToast } from "../_design-system/components/Toast";
import { companyPath } from "../enterprise/_lib/api-client";
import { BizProblem } from "../enterprise/_lib/biz-ui";
import { BeyondCap, CenterHeader, CenterSplit, Distribution, SidePanel } from "../enterprise/_centers/CenterShell";
import { portfolioFigures, scheduleElapsed, segments } from "../enterprise/_centers/figures";
import { PROJECT_STATUSES, canBiz, countInOrder, groupInOrder, isProjectOverdue, sortProjects } from "../enterprise/_lib/business-logic";
import type { Project } from "../enterprise/_lib/business-logic";
import { Ltr, UserRef } from "../enterprise/_lib/centre-ui";
import { formatDate, formatNumber } from "../enterprise/_lib/i18n";
import { useSession } from "../enterprise/_lib/session";
import { RequirePermission } from "../enterprise/_lib/ui";
import { useAction } from "../enterprise/_lib/use-action";
import { useNow } from "../enterprise/_lib/use-now";
import { useOffsetList } from "../enterprise/_lib/use-offset-list";
import type { OffsetPage } from "../enterprise/_lib/use-offset-list";

const PAGE = 100, CAP = 500;
const TONE: Record<string, Tone> = { active: "success", planned: "info", on_hold: "warning", completed: "neutral", cancelled: "error" };
const CLOSED = new Set(["completed", "cancelled"]);
type Form = { name: string; description: string; status: string };
const EMPTY: Form = { name: "", description: "", status: "planned" };

function useDebounced<T>(value: T, ms = 350): T {
  const [v, setV] = useState(value);
  useEffect(() => { const id = setTimeout(() => setV(value), ms); return () => clearTimeout(id); }, [value, ms]);
  return v;
}

function ProjectsView() {
  const { t, lang, client, orgId, can, me } = useSession();
  const toast = useToast();
  const now = useNow();
  const [status, setStatus] = useState("");
  const [query, setQuery] = useState("");
  const search = useDebounced(query.trim());

  const fetchPage = useCallback((offset: number) =>
    client.get<OffsetPage<Project>>(companyPath(orgId as number, "/projects"), { query: { limit: PAGE, offset, status, search } }), [client, orgId, status, search]);
  const [cap, setCap] = useState(CAP);
  const list = useOffsetList<Project>(fetchPage, orgId !== null, { auto: true, cap });

  const [openId, setOpenId] = useState<number | null>(null);
  const [mode, setMode] = useState<"view" | "edit">("view");
  const [editForm, setEditForm] = useState<Form>(EMPTY);
  const [newOpen, setNewOpen] = useState(false);
  const [form, setForm] = useState<Form>(EMPTY);
  const [confirmDel, setConfirmDel] = useState<Project | null>(null);
  const create = useAction(), save = useAction(), del = useAction();
  const canCreate = canBiz(can, "projects", "create"), canEdit = canBiz(can, "projects", "edit"), canDelete = canBiz(can, "projects", "delete");

  const statusName = (s: string) => { const k = `bz_pj_status_${s}`; const v = t(k); return v === k ? s : v; };
  const counts = useMemo(() => countInOrder(list.items, (p) => p.status), [list.items]);
  const grouped = useMemo(() => groupInOrder(list.items, PROJECT_STATUSES, (p) => p.status), [list.items]);
  const overdue = useMemo(() => list.items.filter((p) => isProjectOverdue(p, now)).length, [list.items, now]);
  const selected = openId !== null ? list.items.find((p) => p.id === openId) ?? null : null;
  const filtered = status !== "" || query.trim() !== "";
  const partial = list.loaded && list.total > list.items.length;
  const clear = () => { setStatus(""); setQuery(""); };
  const num = (n: number) => formatNumber(lang, n);
  const fig = useMemo(() => portfolioFigures(list.items), [list.items]);
  const dist = useMemo(() => segments(PROJECT_STATUSES, list.items.map((p) => p.status)), [list.items]);
  const open = useMemo(() => sortProjects(list.items.filter((p) => !CLOSED.has(p.status) && p.due_at), now), [list.items, now]);

  function openProject(p: Project) { setOpenId(p.id); setMode("view"); save.clear(); del.clear(); }
  function beginEdit(p: Project) { setEditForm({ name: p.name, description: p.description ?? "", status: p.status }); setMode("edit"); save.clear(); }

  async function submitNew(e: React.FormEvent) {
    e.preventDefault(); if (create.busy || orgId === null) return;
    const made = await create.run(() => client.post<Project>(companyPath(orgId, "/projects"), { body: { ...form } }));
    if (made === undefined) return;
    toast.push("success", t("bz_pj_created", { name: made?.name || form.name })); setForm(EMPTY); setNewOpen(false); void list.reload();
  }
  async function submitEdit(e: React.FormEvent) {
    e.preventDefault(); if (save.busy || orgId === null || !selected) return;
    const ok = await save.run(() => client.patch<Project>(companyPath(orgId, `/projects/${selected.id}`), { body: { ...editForm } }));
    if (ok === undefined) return;
    list.replace((x) => x.id === selected.id, { ...selected, ...ok }); toast.push("success", t("bz_updated")); setMode("view"); void list.reload();
  }
  async function remove() {
    if (!confirmDel || orgId === null) return;
    const target = confirmDel;
    const ok = await del.run(() => client.del(companyPath(orgId, `/projects/${target.id}`)));
    if (ok === undefined) return;
    toast.push("success", t("bz_deleted")); setConfirmDel(null); setOpenId(null); void list.reload();
  }

  const row = (p: Project) => {
    const od = isProjectOverdue(p, now);
    const elapsed = CLOSED.has(p.status) ? null : scheduleElapsed(p.start_at, p.due_at, now);
    return (
      <li key={p.id}>
        <button type="button" className={`ct-row${od ? " is-overdue" : ""}`} aria-haspopup="dialog" onClick={() => openProject(p)}>
          <span><strong>{p.name}</strong><small className="bz-clamp">{p.description || t("bz_pj_noDesc")}</small></span>
          <span><small><bdi dir="ltr">#{p.id}</bdi></small>{p.owner_user_id !== null && <small>{t("bz_pj_owner")}: <UserRef id={p.owner_user_id} meId={me?.id ?? null} /></small>}</span>
          <span>
            {p.due_at ? <span className={od ? "tk-overdue" : undefined}>{od ? `${t("bz_pj_overdue")} · ` : ""}{t("bz_pj_due")}: {formatDate(lang, p.due_at)}</span> : <span>{t("bz_pj_noDue")}</span>}
            {elapsed === null ? <small>{t("CT_pj_noWindow")}</small> : <><span className="ct-track" aria-hidden="true"><span style={{ width: `${elapsed}%` }} /></span><small>{t("CT_pj_elapsed", { n: num(elapsed) })}</small></>}
          </span>
        </button>
      </li>
    );
  };
  const visibleGroups = grouped.groups.filter((g) => (status === "" || g.key === status) && (g.items.length > 0 || status !== ""));

  return (
    <>
      <CenterHeader title={t("nav_projects")} purpose={t("bz_pj_sub")} figuresLabel={t("bz_pj_portfolio")}
        note={partial ? t("bz_partial", { n: num(list.items.length), m: num(list.total) }) : undefined}
        figures={list.loaded && list.items.length > 0 ? [
          { id: "active", label: statusName("active"), value: num(fig.active), tone: "success" },
          { id: "planned", label: statusName("planned"), value: num(fig.planned), tone: "info" },
          { id: "hold", label: statusName("on_hold"), value: num(fig.onHold), tone: fig.onHold > 0 ? "warning" : undefined },
          { id: "overdue", label: t("bz_pj_overdueCount"), value: num(overdue), foot: t("bz_pj_overdueRule"), tone: overdue > 0 ? "error" : undefined },
        ] : undefined}>
        <Button onClick={() => void list.reload()} loading={list.loading && list.loaded} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
        {canCreate && <Button variant="primary" icon={<Icon name="plus" size={16} />} onClick={() => { setNewOpen(true); create.clear(); }}>{t("bz_pj_new")}</Button>}
      </CenterHeader>

      <CenterSplit asideLabel={t("CT_pj_deadlines")} aside={
        <SidePanel id="ct-pj-next" title={t("CT_pj_deadlines")} hint={t("CT_pj_deadlinesHint")}>
          {open.length === 0 ? <p className="au-note">{t("CT_pj_noDeadlines")}</p>
            : <ul className="ct-list">{open.slice(0, 6).map((p) => (
              <li key={p.id}><button type="button" className="au-linkbtn" aria-haspopup="dialog" onClick={() => openProject(p)}>{p.name}</button>
                <span className={isProjectOverdue(p, now) ? "tk-overdue" : "au-note"}>{isProjectOverdue(p, now) ? `${t("bz_pj_overdue")} · ` : ""}{formatDate(lang, p.due_at)}</span></li>))}</ul>}
        </SidePanel>}>
      {list.loaded && list.items.length > 0 && <Distribution segments={dist} label={t("CT_pj_mix")} name={statusName} />}

      <FilterBar label={t("ui_filters")} summary={list.loaded ? <>{t("bz_loadedOfTotal", { n: formatNumber(lang, list.items.length), m: formatNumber(lang, list.total) })} · {t("bz_searchNote")}</> : undefined}
        actions={filtered ? <Button size="sm" variant="ghost" onClick={clear}>{t("ui_clear")}</Button> : undefined}>
        <div className="au-filter">
          <FilterChips label={t("bz_pj_status")} value={status} onChange={setStatus} allLabel={{ value: "", label: t("ui_all") }}
            options={PROJECT_STATUSES.map((s) => ({ value: s, label: statusName(s), count: status === "" && search === "" && list.loaded ? counts[s] ?? 0 : undefined }))} />
        </div>
        <FilterSearch label={t("bz_search")} value={query} onChange={setQuery} placeholder={t("bz_searchPh")} />
      </FilterBar>

      <BizProblem error={list.error} onRetry={() => void list.reload()} />
      {!list.loaded && list.loading ? <LoadingState label={t("loading")} />
        : list.loaded && list.items.length === 0 ? <EmptyState icon="project" title={filtered ? t("bz_noMatch") : t("bz_pj_empty")} action={filtered ? <Button size="sm" onClick={clear}>{t("ui_clear")}</Button> : undefined} />
        : list.loaded && (
          <div className="bz-portfolio">
            {visibleGroups.map(({ key, items }) => {
              const sorted = sortProjects(items, now);
              const head = <><span className={`bz-dot bz-tone-${TONE[key] ?? "neutral"}`} aria-hidden="true" /><h2>{statusName(key)}</h2><span className="au-tab-count">{items.length}</span></>;
              const body = items.length === 0 ? <p className="tk-empty">{t("bz_cu_laneEmpty")}</p> : <ul className="ct-register">{sorted.map(row)}</ul>;
              return CLOSED.has(key) && status === "" ? (
                <details key={key} className="bz-group bz-group--closed"><summary className="bz-group-head">{head}</summary>{body}</details>
              ) : (
                <section key={key} className="bz-group" aria-labelledby={`pj-g-${key}`}><div className="bz-group-head" id={`pj-g-${key}`}>{head}</div>{body}</section>
              );
            })}
            {grouped.other.length > 0 && <section className="bz-group"><div className="bz-group-head"><h2>{t("bz_cu_other")}</h2><span className="au-tab-count">{grouped.other.length}</span></div><ul className="ct-register">{grouped.other.map(row)}</ul></section>}
            {status === "" && (counts.completed || counts.cancelled) ? <p className="au-note">{t("bz_pj_closedNote")}</p> : null}
          </div>
        )}
      <BeyondCap capped={list.capped} loaded={list.items.length} onMore={() => setCap((c) => c + CAP)} />
      </CenterSplit>

      {selected && (
        <Drawer open onClose={() => setOpenId(null)} size="lg" title={selected.name} closeLabel={t("ui_closePanel")}
          subtitle={<><Badge tone={TONE[selected.status] ?? "neutral"}>{statusName(selected.status)}</Badge><bdi dir="ltr">#{selected.id}</bdi>{isProjectOverdue(selected, now) && <span className="tk-overdue">{t("bz_pj_overdue")}</span>}</>}
          footer={mode === "view" ? (canEdit || canDelete) ? <>
            {canDelete && <Button variant="danger" onClick={() => setConfirmDel(selected)}>{t("bz_delete")}</Button>}
            {canEdit && <Button variant="primary" onClick={() => beginEdit(selected)}>{t("bz_edit")}</Button>}
          </> : undefined : <>
            <Button onClick={() => setMode("view")} disabled={save.busy}>{t("cancel")}</Button>
            <Button variant="primary" type="submit" form="pj-edit-form" loading={save.busy} disabled={editForm.name.trim().length < 2}>{save.busy ? t("bz_saving") : t("bz_saveChanges")}</Button>
          </>}>
          {mode === "view" ? (
            <>
              <BizProblem error={del.error} />
              <section className="au-block" aria-labelledby="pj-desc"><h3 id="pj-desc">{t("description")}</h3><p style={{ margin: 0, whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{selected.description || t("bz_pj_noDesc")}</p></section>
              <dl className="au-kv">
                <dt>{t("bz_pj_status")}</dt><dd>{statusName(selected.status)}</dd>
                <dt>{t("bz_pj_owner")}</dt><dd>{selected.owner_user_id === null ? "—" : <UserRef id={selected.owner_user_id} meId={me?.id ?? null} />}</dd>
                <dt>{t("bz_pj_start")}</dt><dd>{selected.start_at ? formatDate(lang, selected.start_at) : "—"}</dd>
                <dt>{t("bz_pj_due")}</dt><dd>{selected.due_at ? formatDate(lang, selected.due_at) : t("bz_pj_noDue")}</dd>
                <dt>{t("bz_id")}</dt><dd><Ltr mono>{selected.id}</Ltr></dd>
              </dl>
              {!canEdit && <p className="au-note"><Icon name="lock" size={14} /> {t("bz_noRight")}</p>}
            </>
          ) : (
            <form id="pj-edit-form" onSubmit={submitEdit} className="au-stack">
              <p className="au-note">{t("bz_editHint")}</p>
              <Input label={t("bz_pj_name")} value={editForm.name} onChange={(e) => setEditForm((f) => ({ ...f, name: e.target.value }))} required minLength={2} maxLength={200} hint={t("bz_minTwo")} />
              <div className="au-field"><label htmlFor="pj-edit-desc">{t("description")}</label>
                <textarea id="pj-edit-desc" className="au-textarea" value={editForm.description} onChange={(e) => setEditForm((f) => ({ ...f, description: e.target.value }))} maxLength={5000} /></div>
              <div className="au-field"><label htmlFor="pj-edit-status">{t("bz_pj_status")}</label>
                <select id="pj-edit-status" className="au-select au-select--field" value={editForm.status} onChange={(e) => setEditForm((f) => ({ ...f, status: e.target.value }))}>
                  {PROJECT_STATUSES.map((s) => <option key={s} value={s}>{statusName(s)}</option>)}</select></div>
              <BizProblem error={save.error} />
            </form>
          )}
        </Drawer>
      )}

      <Drawer open={newOpen} onClose={() => setNewOpen(false)} title={t("bz_pj_new")} closeLabel={t("ui_closePanel")}
        footer={<>
          <Button onClick={() => setNewOpen(false)}>{t("cancel")}</Button>
          <Button variant="primary" type="submit" form="pj-new-form" loading={create.busy} disabled={!canCreate || form.name.trim().length < 2}>{create.busy ? t("creating") : t("create")}</Button>
        </>}>
        <form id="pj-new-form" onSubmit={submitNew} className="au-stack">
          <Input label={t("bz_pj_name")} value={form.name} onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))} required minLength={2} maxLength={200} hint={t("bz_minTwo")} />
          <div className="au-field"><label htmlFor="pj-new-desc">{t("description")}</label>
            <textarea id="pj-new-desc" className="au-textarea" value={form.description} onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))} maxLength={5000} /></div>
          <div className="au-field"><label htmlFor="pj-new-status">{t("bz_pj_status")}</label>
            <select id="pj-new-status" className="au-select au-select--field" value={form.status} onChange={(e) => setForm((f) => ({ ...f, status: e.target.value }))}>
              {PROJECT_STATUSES.map((s) => <option key={s} value={s}>{statusName(s)}</option>)}</select></div>
          <BizProblem error={create.error} />
        </form>
      </Drawer>

      <ConfirmDialog open={confirmDel !== null} tone="danger" title={t("bz_deleteTitle")} confirmLabel={del.busy ? t("bz_deleting") : t("bz_delete")} cancelLabel={t("cancel")}
        busy={del.busy} onConfirm={() => void remove()} onCancel={() => setConfirmDel(null)}>
        {t("bz_deleteBody", { name: confirmDel?.name ?? "" })}
      </ConfirmDialog>
    </>
  );
}

export default function ProjectsPage() {
  return <RequirePermission permission="projects.read"><ProjectsView /></RequirePermission>;
}
