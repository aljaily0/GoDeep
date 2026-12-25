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
import { BeyondCap, CenterHeader, CenterSplit, SidePanel } from "../enterprise/_centers/CenterShell";
import { customerFigures, missingContact, newest } from "../enterprise/_centers/figures";
import { CUSTOMER_STAGES, canBiz, countInOrder, groupInOrder, stageShares } from "../enterprise/_lib/business-logic";
import type { Customer } from "../enterprise/_lib/business-logic";
import { Ltr } from "../enterprise/_lib/centre-ui";
import { formatDate, formatNumber } from "../enterprise/_lib/i18n";
import { useSession } from "../enterprise/_lib/session";
import { RequirePermission } from "../enterprise/_lib/ui";
import { useAction } from "../enterprise/_lib/use-action";
import { useOffsetList } from "../enterprise/_lib/use-offset-list";
import type { OffsetPage } from "../enterprise/_lib/use-offset-list";

const PAGE = 100, CAP = 500;
const STAGE_TONE: Record<string, Tone> = { lead: "neutral", qualified: "info", proposal: "warning", customer: "success", lost: "error" };
type Form = { name: string; email: string; stage: string };
const EMPTY: Form = { name: "", email: "", stage: "lead" };

function useDebounced<T>(value: T, ms = 350): T {
  const [v, setV] = useState(value);
  useEffect(() => { const id = setTimeout(() => setV(value), ms); return () => clearTimeout(id); }, [value, ms]);
  return v;
}

function CustomersView() {
  const { t, lang, client, orgId, can } = useSession();
  const toast = useToast();
  const [stage, setStage] = useState("");
  const [query, setQuery] = useState("");
  const search = useDebounced(query.trim());
  const [view, setView] = useState<"board" | "list">("board");

  const fetchPage = useCallback((offset: number) =>
    client.get<OffsetPage<Customer>>(companyPath(orgId as number, "/customers"), { query: { limit: PAGE, offset, stage, search } }), [client, orgId, stage, search]);
  const [cap, setCap] = useState(CAP);
  const list = useOffsetList<Customer>(fetchPage, orgId !== null, { auto: true, cap });

  const [openId, setOpenId] = useState<number | null>(null);
  const [mode, setMode] = useState<"view" | "edit">("view");
  const [editForm, setEditForm] = useState<Form>(EMPTY);
  const [newOpen, setNewOpen] = useState(false);
  const [form, setForm] = useState<Form>(EMPTY);
  const [confirmDel, setConfirmDel] = useState<Customer | null>(null);
  const create = useAction(), save = useAction(), move = useAction(), del = useAction();

  const canCreate = canBiz(can, "customers", "create"), canEdit = canBiz(can, "customers", "edit"), canDelete = canBiz(can, "customers", "delete");
  const selected = openId !== null ? list.items.find((c) => c.id === openId) ?? null : null;
  const stageName = (s: string) => { const k = `bz_cu_stage_${s}`; const v = t(k); return v === k ? s : v; };
  const counts = useMemo(() => countInOrder(list.items, (c) => c.stage), [list.items]);
  const shares = useMemo(() => stageShares(counts, CUSTOMER_STAGES), [counts]);
  const grouped = useMemo(() => groupInOrder(list.items, CUSTOMER_STAGES, (c) => c.stage), [list.items]);
  const filtered = stage !== "" || query.trim() !== "";
  const partial = list.loaded && list.total > list.items.length;
  const fig = useMemo(() => customerFigures(list.items), [list.items]);
  const recent = useMemo(() => newest(list.items, 5), [list.items]);
  const unreachable = useMemo(() => missingContact(list.items), [list.items]);
  const num = (n: number) => formatNumber(lang, n);
  const recordLink = (c: Customer) => <button type="button" className="au-linkbtn" aria-haspopup="dialog" onClick={() => openCustomer(c)}>{c.name}</button>;

  function openCustomer(c: Customer) { setOpenId(c.id); setMode("view"); move.clear(); del.clear(); save.clear(); }
  function beginEdit(c: Customer) { setEditForm({ name: c.name, email: c.email ?? "", stage: c.stage }); setMode("edit"); save.clear(); }

  async function submitNew(e: React.FormEvent) {
    e.preventDefault(); if (create.busy || orgId === null) return;
    // same body the classic form sent: name, email, stage
    const ok = await create.run(() => client.post(companyPath(orgId, "/customers"), { body: { ...form } }));
    if (ok === undefined) return;
    toast.push("success", t("bz_saved")); setForm(EMPTY); setNewOpen(false); void list.reload();
  }
  async function submitEdit(e: React.FormEvent) {
    e.preventDefault(); if (save.busy || orgId === null || !selected) return;
    const ok = await save.run(() => client.patch<Customer>(companyPath(orgId, `/customers/${selected.id}`), { body: { ...editForm } }));
    if (ok === undefined) return;
    list.replace((x) => x.id === selected.id, { ...selected, ...ok }); toast.push("success", t("bz_updated")); setMode("view"); void list.reload();
  }
  async function moveTo(c: Customer, to: string) {
    if (move.busy || orgId === null || to === c.stage) return;
    const ok = await move.run(() => client.patch<Customer>(companyPath(orgId, `/customers/${c.id}`), { body: { stage: to } }));
    if (ok === undefined) return;
    list.replace((x) => x.id === c.id, { ...c, ...ok }); toast.push("success", t("bz_cu_moved", { stage: stageName(to) })); void list.reload();
  }
  async function remove() {
    if (!confirmDel || orgId === null) return;
    const target = confirmDel;
    const ok = await del.run(() => client.del(companyPath(orgId, `/customers/${target.id}`)));
    if (ok === undefined) return;
    toast.push("success", t("bz_deleted")); setConfirmDel(null); setOpenId(null); void list.reload();
  }

  const card = (c: Customer) => (
    <button key={c.id} type="button" className="bz-card" aria-haspopup="dialog" aria-label={t("bz_openRecord", { name: c.name })} onClick={() => openCustomer(c)}>
      <span className="bz-card-title">{c.name}</span>
      <span className="bz-card-sub">{c.email ? <Ltr>{c.email}</Ltr> : t("bz_cu_noEmail")}</span>
      <span className="bz-card-meta"><bdi dir="ltr">#{c.id}</bdi><span>{formatDate(lang, c.created_at)}</span></span>
    </button>
  );
  const lanes = grouped.groups.filter((g) => stage === "" || g.key === stage);

  return (
    <>
      <CenterHeader title={t("nav_customers")} purpose={t("bz_cu_sub")} figuresLabel={t("CT_figures")}
        note={partial ? t("bz_partial", { n: num(list.items.length), m: num(list.total) }) : undefined}
        figures={list.loaded && !filtered ? [
          { id: "total", label: t("CT_cu_relationships"), value: num(list.total) },
          { id: "open", label: t("CT_cu_open"), value: num(fig.open), foot: t("CT_cu_openFoot"), tone: "info" },
          { id: "won", label: t("CT_cu_won"), value: num(fig.won), tone: "success" },
          { id: "rate", label: t("CT_cu_winRate"), value: fig.winRate === null ? t("CT_notYet") : `${num(fig.winRate)}%`, foot: t("CT_cu_winRateFoot") },
        ] : undefined}>
        <div className="au-inline" role="group" aria-label={t("bz_viewLabel")}>
          <button type="button" className="au-chip" aria-pressed={view === "board"} onClick={() => setView("board")}><Icon name="columns" size={14} />{t("bz_viewBoard")}</button>
          <button type="button" className="au-chip" aria-pressed={view === "list"} onClick={() => setView("list")}><Icon name="list" size={14} />{t("bz_viewList")}</button>
        </div>
        <Button onClick={() => void list.reload()} loading={list.loading && list.loaded} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
        {canCreate && <Button variant="primary" icon={<Icon name="plus" size={16} />} onClick={() => { setNewOpen(true); create.clear(); }}>{t("bz_cu_new")}</Button>}
      </CenterHeader>

      <CenterSplit asideLabel={t("CT_cu_side")} aside={<>
        <SidePanel id="ct-cu-recent" title={t("CT_cu_recent")}>
          {recent.length === 0 ? <p className="au-note">{t("CT_noRecords")}</p>
            : <ul className="ct-list">{recent.map((c) => <li key={c.id}>{recordLink(c)}<span className="au-note">{formatDate(lang, c.created_at)}</span></li>)}</ul>}
        </SidePanel>
        <SidePanel id="ct-cu-reach" title={t("CT_cu_noContact")} hint={t("CT_cu_noContactHint")}>
          {unreachable.length === 0 ? <p className="au-note">{t("CT_cu_allReachable")}</p> : <>
            <ul className="ct-list">{unreachable.slice(0, 5).map((c) => <li key={c.id}>{recordLink(c)}<Badge tone={STAGE_TONE[c.stage] ?? "neutral"}>{stageName(c.stage)}</Badge></li>)}</ul>
            {unreachable.length > 5 && <p className="au-note">{t("CT_more", { n: num(unreachable.length - 5) })}</p>}
          </>}
        </SidePanel>
      </>}>

      {list.loaded && list.items.length > 0 && (
        <section className="bz-funnel" aria-label={t("bz_cu_funnel")}>
          <div className="bz-funnel-head"><h2>{t("bz_cu_funnel")}</h2><span className="au-note">{partial ? t("bz_partial", { n: formatNumber(lang, list.items.length), m: formatNumber(lang, list.total) }) : t("bz_total", { n: formatNumber(lang, list.total) })}</span></div>
          <div className="bz-funnel-bar" role="img" aria-label={shares.map((s) => `${stageName(s.key)}: ${s.count}`).join(", ")}>
            {shares.filter((s) => s.count > 0).map((s) => <span key={s.key} className={`bz-seg bz-seg--${s.key}`} style={{ flexGrow: s.count }} title={`${stageName(s.key)}: ${s.count}`} />)}
          </div>
          <ul className="bz-funnel-legend">
            {shares.map((s) => <li key={s.key}><span className={`bz-dot bz-seg--${s.key}`} aria-hidden="true" />{stageName(s.key)} <strong>{formatNumber(lang, s.count)}</strong>{s.count > 0 && <span className="au-note"> {formatNumber(lang, s.pct)}%</span>}</li>)}
          </ul>
        </section>
      )}

      <FilterBar label={t("ui_filters")} summary={list.loaded ? <>{t("bz_loadedOfTotal", { n: formatNumber(lang, list.items.length), m: formatNumber(lang, list.total) })} · {t("bz_cu_serverFilter")} {t("bz_searchNote")}</> : undefined}
        actions={filtered ? <Button size="sm" variant="ghost" onClick={() => { setStage(""); setQuery(""); }}>{t("ui_clear")}</Button> : undefined}>
        <div className="au-filter">
          <FilterChips label={t("bz_cu_stage")} value={stage} onChange={setStage} allLabel={{ value: "", label: t("ui_all") }}
            options={CUSTOMER_STAGES.map((s) => ({ value: s, label: stageName(s), count: stage === "" && search === "" && list.loaded ? counts[s] ?? 0 : undefined }))} />
        </div>
        <FilterSearch label={t("bz_search")} value={query} onChange={setQuery} placeholder={t("bz_searchPh")} />
      </FilterBar>

      <BizProblem error={list.error} onRetry={() => void list.reload()} />
      {!list.loaded && list.loading ? <LoadingState label={t("loading")} />
        : list.loaded && list.items.length === 0 ? <EmptyState icon="users" title={filtered ? t("bz_noMatch") : t("bz_cu_empty")} action={filtered ? <Button size="sm" onClick={() => { setStage(""); setQuery(""); }}>{t("ui_clear")}</Button> : undefined} />
        : list.loaded && view === "board" ? (
          <div className="bz-pipe" role="list" aria-label={t("bz_cu_pipelineLabel")}>
            {lanes.map(({ key, items }) => (
              <section key={key} className={`bz-lane bz-lane--${key}`} role="listitem" aria-labelledby={`cu-lane-${key}`}>
                <h2 className="bz-lane-head" id={`cu-lane-${key}`}><span>{stageName(key)}</span><span className="au-tab-count">{items.length}</span></h2>
                <div className="bz-lane-body">{items.length === 0 ? <p className="tk-empty">{t("bz_cu_laneEmpty")}</p> : items.map(card)}</div>
              </section>))}
            {stage === "" && grouped.other.length > 0 && (
              <section className="bz-lane" role="listitem" aria-labelledby="cu-lane-other">
                <h2 className="bz-lane-head" id="cu-lane-other"><span>{t("bz_cu_other")}</span><span className="au-tab-count">{grouped.other.length}</span></h2>
                <div className="bz-lane-body">{grouped.other.map(card)}</div>
              </section>)}
          </div>
        ) : list.loaded && (
          <div className="au-table-wrap" role="region" aria-label={t("nav_customers")} tabIndex={0}>
            <table className="au-table au-table--stack">
              <caption className="au-sr-only">{t("nav_customers")}</caption>
              <thead><tr><th scope="col">{t("bz_name")}</th><th scope="col">{t("bz_email")}</th><th scope="col">{t("bz_cu_stage")}</th><th scope="col">{t("createdAt")}</th><th scope="col">{t("actions")}</th></tr></thead>
              <tbody>{list.items.map((c) => (
                <tr key={c.id}>
                  <td><button type="button" className="au-linkbtn" aria-haspopup="dialog" onClick={() => openCustomer(c)}>{c.name}</button><div className="muted"><bdi dir="ltr">#{c.id}</bdi></div></td>
                  <td><span className="au-cell-label">{t("bz_email")}</span>{c.email ? <Ltr>{c.email}</Ltr> : "—"}</td>
                  <td><span className="au-cell-label">{t("bz_cu_stage")}</span><Badge tone={STAGE_TONE[c.stage] ?? "neutral"}>{stageName(c.stage)}</Badge></td>
                  <td><span className="au-cell-label">{t("createdAt")}</span>{formatDate(lang, c.created_at)}</td>
                  <td><span className="au-cell-label">{t("actions")}</span><Button size="sm" variant="ghost" onClick={() => openCustomer(c)}>{t("view")}</Button></td>
                </tr>))}</tbody>
            </table>
          </div>
        )}
      <BeyondCap capped={list.capped} loaded={list.items.length} onMore={() => setCap((c) => c + CAP)} />
      </CenterSplit>

      {selected && (
        <Drawer open onClose={() => setOpenId(null)} size="lg" title={selected.name} closeLabel={t("ui_closePanel")}
          subtitle={<><Badge tone={STAGE_TONE[selected.stage] ?? "neutral"}>{stageName(selected.stage)}</Badge><bdi dir="ltr">#{selected.id}</bdi></>}
          footer={mode === "view" ? (canEdit || canDelete) ? <>
            {canDelete && <Button variant="danger" onClick={() => setConfirmDel(selected)}>{t("bz_delete")}</Button>}
            {canEdit && <Button variant="primary" icon={<Icon name="check" size={16} />} onClick={() => beginEdit(selected)}>{t("bz_edit")}</Button>}
          </> : undefined : <>
            <Button onClick={() => setMode("view")} disabled={save.busy}>{t("cancel")}</Button>
            <Button variant="primary" type="submit" form="cu-edit-form" loading={save.busy} disabled={editForm.name.trim().length < 2}>{save.busy ? t("bz_saving") : t("bz_saveChanges")}</Button>
          </>}>
          {mode === "view" ? (
            <>
              <BizProblem error={move.error ?? del.error} />
              <section className="au-block" aria-labelledby="cu-stage-h">
                <h3 id="cu-stage-h">{t("bz_cu_moveTo")}</h3>
                <ol className="bz-stepper">
                  {CUSTOMER_STAGES.map((s) => (
                    <li key={s}><button type="button" className={`bz-step bz-step--${s}`} aria-pressed={selected.stage === s} disabled={!canEdit || move.busy}
                      title={canEdit ? undefined : t("bz_noRight")} onClick={() => void moveTo(selected, s)}>{stageName(s)}</button></li>))}
                </ol>
                {!canEdit && <p className="au-note" style={{ marginTop: 8 }}><Icon name="lock" size={14} /> {t("bz_noRight")}</p>}
              </section>
              <dl className="au-kv">
                <dt>{t("bz_email")}</dt><dd>{selected.email ? <Ltr>{selected.email}</Ltr> : "—"}</dd>
                <dt>{t("bz_cu_phone")}</dt><dd>{selected.phone ? <Ltr>{selected.phone}</Ltr> : "—"}</dd>
                <dt>{t("bz_cu_source")}</dt><dd>{selected.source || "—"}</dd>
                <dt>{t("createdAt")}</dt><dd>{formatDate(lang, selected.created_at)}</dd>
                <dt>{t("bz_id")}</dt><dd><Ltr mono>{selected.id}</Ltr></dd>
              </dl>
              {selected.notes && <section className="au-block" aria-labelledby="cu-notes"><h3 id="cu-notes">{t("bz_cu_notes")}</h3><p style={{ margin: 0, whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{selected.notes}</p></section>}
            </>
          ) : (
            <form id="cu-edit-form" onSubmit={submitEdit} className="au-stack">
              <p className="au-note">{t("bz_editHint")}</p>
              <Input label={t("bz_name")} value={editForm.name} onChange={(e) => setEditForm((f) => ({ ...f, name: e.target.value }))} required minLength={2} maxLength={200} hint={t("bz_minTwo")} />
              <Input label={t("bz_email")} type="email" dir="ltr" value={editForm.email} onChange={(e) => setEditForm((f) => ({ ...f, email: e.target.value }))} maxLength={320} />
              <div className="au-field"><label htmlFor="cu-edit-stage">{t("bz_cu_stage")}</label>
                <select id="cu-edit-stage" className="au-select au-select--field" value={editForm.stage} onChange={(e) => setEditForm((f) => ({ ...f, stage: e.target.value }))}>
                  {CUSTOMER_STAGES.map((s) => <option key={s} value={s}>{stageName(s)}</option>)}</select></div>
              <BizProblem error={save.error} />
            </form>
          )}
        </Drawer>
      )}

      <Drawer open={newOpen} onClose={() => setNewOpen(false)} title={t("bz_cu_new")} closeLabel={t("ui_closePanel")}
        footer={<>
          <Button onClick={() => setNewOpen(false)}>{t("cancel")}</Button>
          <Button variant="primary" type="submit" form="cu-new-form" loading={create.busy} disabled={!canCreate || form.name.trim().length < 2}>{create.busy ? t("bz_saving") : t("bz_save")}</Button>
        </>}>
        <form id="cu-new-form" onSubmit={submitNew} className="au-stack">
          <Input label={t("bz_name")} value={form.name} onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))} required minLength={2} maxLength={200} hint={t("bz_minTwo")} />
          <Input label={t("bz_email")} type="email" dir="ltr" value={form.email} onChange={(e) => setForm((f) => ({ ...f, email: e.target.value }))} maxLength={320} />
          <div className="au-field"><label htmlFor="cu-new-stage">{t("bz_cu_stage")}</label>
            <select id="cu-new-stage" className="au-select au-select--field" value={form.stage} onChange={(e) => setForm((f) => ({ ...f, stage: e.target.value }))}>
              {CUSTOMER_STAGES.map((s) => <option key={s} value={s}>{stageName(s)}</option>)}</select>
            <span className="au-field-hint">{t("bz_cu_createdNote")}</span></div>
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

export default function CustomersPage() {
  return <RequirePermission permission="crm.read"><CustomersView /></RequirePermission>;
}
