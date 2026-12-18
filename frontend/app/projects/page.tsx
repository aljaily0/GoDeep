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
import { MetricCard } from "../_design-system/components/MetricCard";
import { EmptyState, LoadingState } from "../_design-system/components/States";
import { useToast } from "../_design-system/components/Toast";
import { companyPath } from "../enterprise/_lib/api-client";
import { BizProblem } from "../enterprise/_lib/biz-ui";
import { PROJECT_STATUSES, canBiz, countInOrder, groupInOrder, isProjectOverdue, sortProjects } from "../enterprise/_lib/business-logic";
import type { Project } from "../enterprise/_lib/business-logic";
import { Ltr, UserRef } from "../enterprise/_lib/centre-ui";
import { formatDate, formatNumber } from "../enterprise/_lib/i18n";
import { useSession } from "../enterprise/_lib/session";
import { PageHeader, RequirePermission } from "../enterprise/_lib/ui";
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
  const { t, lang, client, orgId, role, me } = useSession();
  const toast = useToast();
  const now = useNow();
  const [status, setStatus] = useState("");
  const [query, setQuery] = useState("");
  const search = useDebounced(query.trim());

  const fetchPage = useCallback((offset: number) =>
    client.get<OffsetPage<Project>>(companyPath(orgId as number, "/projects"), { query: { limit: PAGE, offset, status, search } }), [client, orgId, status, search]);
  const list = useOffsetList<Project>(fetchPage, orgId !== null, { auto: true, cap: CAP });

  const [openId, setOpenId] = useState<number | null>(null);
  const [mode, setMode] = useState<"view" | "edit">("view");
  const [editForm, setEditForm] = useState<Form>(EMPTY);
  const [newOpen, setNewOpen] = useState(false);
  const [form, setForm] = useState<Form>(EMPTY);
  const [confirmDel, setConfirmDel] = useState<Project | null>(null);
  const create = useAction(), save = useAction(), del = useAction();
  const canCreate = canBiz(role, "projects", "create"), canEdit = canBiz(role, "projects", "edit"), canDelete = canBiz(role, "projects", "delete");

  const statusName = (s: string) => { const k = `bz_pj_status_${s}`; const v = t(k); return v === k ? s : v; };
  const counts = useMemo(() => countInOrder(list.items, (p) => p.status), [list.items]);
  const grouped = useMemo(() => groupInOrder(list.items, PROJECT_STATUSES, (p) => p.status), [list.items]);
  const overdue = useMemo(() => list.items.filter((p) => isProjectOverdue(p, now)).length, [list.items, now]);
  const selected = openId !== null ? list.items.find((p) => p.id === openId) ?? null : null;
  const filtered = status !== "" || query.trim() !== "";
  const partial = list.loaded && list.total > list.items.length;
  const clear = () => { setStatus(""); setQuery(""); };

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

  const card = (p: Project) => {
    const od = isProjectOverdue(p, now);
    return (
      <button key={p.id} type="button" className={`bz-card bz-proj${od ? " is-overdue" : ""}`} aria-haspopup="dialog" aria-label={t("bz_openRecord", { name: p.name })} onClick={() => openProject(p)}>
        <span className="bz-card-title">{p.name}</span>
        <span className="bz-card-sub bz-clamp">{p.description || t("bz_pj_noDesc")}</span>
        <span className="bz-card-meta">
          <bdi dir="ltr">#{p.id}</bdi>
          {p.owner_user_id !== null && <span>{t("bz_pj_owner")}: <UserRef id={p.owner_user_id} meId={me?.id ?? null} /></span>}
          {p.due_at ? <span className={od ? "tk-overdue" : undefined}>{od ? `${t("bz_pj_overdue")} · ` : ""}{t("bz_pj_due")}: {formatDate(lang, p.due_at)}</span> : <span>{t("bz_pj_noDue")}</span>}
        </span>
      </button>
    );
  };
  const visibleGroups = grouped.groups.filter((g) => (status === "" || g.key === status) && (g.items.length > 0 || status !== ""));

  return (
    <>
      <PageHeader title={t("nav_projects")} description={t("bz_pj_sub")}>
        <Button onClick={() => void list.reload()} loading={list.loading && list.loaded} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
        {canCreate && <Button variant="primary" icon={<Icon name="plus" size={16} />} onClick={() => { setNewOpen(true); create.clear(); }}>{t("bz_pj_new")}</Button>}
      </PageHeader>

      {list.loaded && list.items.length > 0 && (
        <section aria-label={t("bz_pj_portfolio")}>
          <div className="cc-grid">
            <MetricCard label={statusName("active")} value={formatNumber(lang, counts.active ?? 0)} tone="success" foot={partial ? t("bz_loadedOfTotal", { n: formatNumber(lang, list.items.length), m: formatNumber(lang, list.total) }) : undefined} />
            <MetricCard label={statusName("planned")} value={formatNumber(lang, counts.planned ?? 0)} tone="info" />
            <MetricCard label={statusName("on_hold")} value={formatNumber(lang, counts.on_hold ?? 0)} tone={(counts.on_hold ?? 0) > 0 ? "warning" : undefined} />
            <MetricCard label={t("bz_pj_overdueCount")} value={formatNumber(lang, overdue)} tone={overdue > 0 ? "error" : undefined} foot={t("bz_pj_overdueRule")} />
          </div>
          {partial && <p className="au-note" role="status">{t("bz_partial", { n: formatNumber(lang, list.items.length), m: formatNumber(lang, list.total) })}</p>}
        </section>
      )}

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
              const body = items.length === 0 ? <p className="tk-empty">{t("bz_cu_laneEmpty")}</p> : <div className="bz-grid">{sorted.map(card)}</div>;
              return CLOSED.has(key) && status === "" ? (
                <details key={key} className="bz-group bz-group--closed"><summary className="bz-group-head">{head}</summary>{body}</details>
              ) : (
                <section key={key} className="bz-group" aria-labelledby={`pj-g-${key}`}><div className="bz-group-head" id={`pj-g-${key}`}>{head}</div>{body}</section>
              );
            })}
            {grouped.other.length > 0 && <section className="bz-group"><div className="bz-group-head"><h2>{t("bz_cu_other")}</h2><span className="au-tab-count">{grouped.other.length}</span></div><div className="bz-grid">{grouped.other.map(card)}</div></section>}
            {status === "" && (counts.completed || counts.cancelled) ? <p className="au-note">{t("bz_pj_closedNote")}</p> : null}
          </div>
        )}
      {list.capped && <p className="au-note" role="status">{t("bz_moreOnServer", { n: formatNumber(lang, list.items.length) })}</p>}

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
