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
import { BeyondCap, CenterHeader } from "../enterprise/_centers/CenterShell";
import { monogram, productFigures } from "../enterprise/_centers/figures";
import { PRODUCT_STAGES, PRODUCT_TYPES, canBiz, countInOrder, filterByType, groupInOrder, priceText } from "../enterprise/_lib/business-logic";
import type { Product } from "../enterprise/_lib/business-logic";
import { Ltr } from "../enterprise/_lib/centre-ui";
import { formatDate, formatNumber } from "../enterprise/_lib/i18n";
import { useSession } from "../enterprise/_lib/session";
import { RequirePermission } from "../enterprise/_lib/ui";
import { useAction } from "../enterprise/_lib/use-action";
import { useOffsetList } from "../enterprise/_lib/use-offset-list";
import type { OffsetPage } from "../enterprise/_lib/use-offset-list";

const PAGE = 100, CAP = 500;
const STAGE_TONE: Record<string, Tone> = { idea: "neutral", discovery: "info", development: "warning", beta: "accent", launched: "success", retired: "neutral" };
type Form = { name: string; product_type: string; description: string; status: string };
const EMPTY: Form = { name: "", product_type: "digital", description: "", status: "idea" };

function useDebounced<T>(value: T, ms = 350): T {
  const [v, setV] = useState(value);
  useEffect(() => { const id = setTimeout(() => setV(value), ms); return () => clearTimeout(id); }, [value, ms]);
  return v;
}

function ProductsView() {
  const { t, lang, client, orgId, can } = useSession();
  const canRead = canBiz(can, "products", "read");
  const toast = useToast();
  const [stage, setStage] = useState("");
  const [type, setType] = useState("");
  const [query, setQuery] = useState("");
  const search = useDebounced(query.trim());

  const fetchPage = useCallback((offset: number) =>
    client.get<OffsetPage<Product>>(companyPath(orgId as number, "/products"), { query: { limit: PAGE, offset, status: stage, search } }), [client, orgId, stage, search]);
  const [cap, setCap] = useState(CAP);
  const [view, setView] = useState<"catalogue" | "lifecycle">("catalogue");
  const list = useOffsetList<Product>(fetchPage, orgId !== null && canRead, { auto: true, cap });

  const [openId, setOpenId] = useState<number | null>(null);
  const [mode, setMode] = useState<"view" | "edit">("view");
  const [editForm, setEditForm] = useState<Form>(EMPTY);
  const [newOpen, setNewOpen] = useState(false);
  const [form, setForm] = useState<Form>(EMPTY);
  const [confirmDel, setConfirmDel] = useState<Product | null>(null);
  const create = useAction(), save = useAction(), del = useAction();
  const canCreate = canBiz(can, "products", "create"), canEdit = canBiz(can, "products", "edit"), canDelete = canBiz(can, "products", "delete");

  const stageName = (s: string) => { const k = `bz_pd_stage_${s}`; const v = t(k); return v === k ? s : v; };
  const typeName = (s: string) => { const k = `bz_pd_type_${s}`; const v = t(k); return v === k ? s : v; };
  const shown = useMemo(() => filterByType(list.items, type), [list.items, type]);
  const counts = useMemo(() => countInOrder(list.items, (p) => p.status), [list.items]);
  const typeCounts = useMemo(() => countInOrder(list.items, (p) => p.product_type), [list.items]);
  const grouped = useMemo(() => groupInOrder(shown, PRODUCT_STAGES, (p) => p.status), [shown]);
  const selected = openId !== null ? list.items.find((p) => p.id === openId) ?? null : null;
  const filtered = stage !== "" || type !== "" || query.trim() !== "";
  const partial = list.loaded && list.total > list.items.length;
  const clear = () => { setStage(""); setType(""); setQuery(""); };

  function openProduct(p: Product) { setOpenId(p.id); setMode("view"); save.clear(); del.clear(); }
  function beginEdit(p: Product) { setEditForm({ name: p.name, product_type: p.product_type, description: p.description ?? "", status: p.status }); setMode("edit"); save.clear(); }

  async function submitNew(e: React.FormEvent) {
    e.preventDefault(); if (create.busy || orgId === null) return;
    const made = await create.run(() => client.post<Product>(companyPath(orgId, "/products"), { body: { ...form } }));
    if (made === undefined) return;
    toast.push("success", t("bz_saved")); setForm(EMPTY); setNewOpen(false); void list.reload();
  }
  async function submitEdit(e: React.FormEvent) {
    e.preventDefault(); if (save.busy || orgId === null || !selected) return;
    const ok = await save.run(() => client.patch<Product>(companyPath(orgId, `/products/${selected.id}`), { body: { ...editForm } }));
    if (ok === undefined) return;
    list.replace((x) => x.id === selected.id, { ...selected, ...ok }); toast.push("success", t("bz_updated")); setMode("view"); void list.reload();
  }
  async function remove() {
    if (!confirmDel || orgId === null) return;
    const target = confirmDel;
    const ok = await del.run(() => client.del(companyPath(orgId, `/products/${target.id}`)));
    if (ok === undefined) return;
    toast.push("success", t("bz_deleted")); setConfirmDel(null); setOpenId(null); void list.reload();
  }

  const card = (p: Product) => {
    const price = priceText(p.monthly_price);
    return (
      <button key={p.id} type="button" className="bz-card" aria-haspopup="dialog" aria-label={t("bz_openRecord", { name: p.name })} onClick={() => openProduct(p)}>
        <span className="bz-card-title">{p.name}</span>
        <span className="bz-card-sub bz-clamp">{p.description || t("bz_pj_noDesc")}</span>
        <span className="bz-card-meta"><Badge tone="accent">{typeName(p.product_type)}</Badge>{price && <span>{t("bz_pd_price")}: <Ltr>{price}</Ltr></span>}<bdi dir="ltr">#{p.id}</bdi></span>
      </button>
    );
  };
  const rail = grouped.groups.filter((g) => stage === "" || g.key === stage);
  const num = (n: number) => formatNumber(lang, n);
  const fig = productFigures(list.items);
  const tile = (p: Product) => {
    const price = priceText(p.monthly_price);
    const at = PRODUCT_STAGES.indexOf(p.status as (typeof PRODUCT_STAGES)[number]);
    return (
      <li key={p.id}>
        <button type="button" className="bz-card" aria-haspopup="dialog" onClick={() => openProduct(p)}>
          <span className="ct-tile-head"><span className="ct-mono" aria-hidden="true">{monogram(p.name)}</span>
            <span><span className="bz-card-title">{p.name}</span><br /><span className="bz-card-sub">{typeName(p.product_type)} · <bdi dir="ltr">#{p.id}</bdi></span></span></span>
          <span className="bz-card-sub bz-clamp">{p.description || t("bz_pj_noDesc")}</span>
          {price ? <span className="ct-price"><Ltr>{price}</Ltr> <span className="au-note">{t("bz_pd_price")}</span></span> : <span className="ct-price ct-price--none">{t("bz_pd_noPrice")}</span>}
          <span className="ct-life" aria-hidden="true">{PRODUCT_STAGES.map((s, i) => <span key={s} className={i <= at ? "is-on" : ""} />)}</span>
          <span className="bz-card-meta"><Badge tone={STAGE_TONE[p.status] ?? "neutral"}>{stageName(p.status)}</Badge></span>
        </button>
      </li>
    );
  };
  if (!canRead) return <div className="ent-alert ent-alert-info" role="note">{t("noPermission")} (<code>products.read</code>)</div>;

  return (
    <>
      <CenterHeader title={t("nav_products")} purpose={t("bz_pd_sub")} figuresLabel={t("CT_figures")}
        note={partial ? t("bz_partial", { n: num(list.items.length), m: num(list.total) }) : undefined}
        figures={list.loaded && !filtered ? [
          { id: "total", label: t("CT_pd_total"), value: num(list.total) },
          { id: "pipe", label: t("CT_pd_pipeline"), value: num(fig.pipeline), tone: "info" },
          { id: "live", label: stageName("launched"), value: num(fig.launched), tone: "success" },
          { id: "retired", label: stageName("retired"), value: num(fig.retired) },
        ] : undefined}>
        <div className="au-inline" role="group" aria-label={t("bz_viewLabel")}>
          <button type="button" className="au-chip" aria-pressed={view === "catalogue"} onClick={() => setView("catalogue")}><Icon name="box" size={14} />{t("CT_pd_viewCatalogue")}</button>
          <button type="button" className="au-chip" aria-pressed={view === "lifecycle"} onClick={() => setView("lifecycle")}><Icon name="list" size={14} />{t("bz_pd_lifecycle")}</button>
        </div>
        <Button onClick={() => void list.reload()} loading={list.loading && list.loaded} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
        {canCreate && <Button variant="primary" icon={<Icon name="plus" size={16} />} onClick={() => { setNewOpen(true); create.clear(); }}>{t("bz_pd_new")}</Button>}
      </CenterHeader>

      <FilterBar label={t("ui_filters")} summary={list.loaded ? <>{t("bz_loadedOfTotal", { n: formatNumber(lang, shown.length), m: formatNumber(lang, list.total) })} · {t("bz_pd_clientFilterNote")} {t("bz_searchNote")}</> : undefined}
        actions={filtered ? <Button size="sm" variant="ghost" onClick={clear}>{t("ui_clear")}</Button> : undefined}>
        <div className="au-filter">
          <FilterChips label={t("bz_pd_stageFilter")} value={stage} onChange={setStage} allLabel={{ value: "", label: t("ui_all") }}
            options={PRODUCT_STAGES.map((s) => ({ value: s, label: stageName(s), count: stage === "" && search === "" && list.loaded ? counts[s] ?? 0 : undefined }))} />
        </div>
        <div className="au-filter">
          <FilterChips label={t("bz_pd_typeFilter")} value={type} onChange={setType} allLabel={{ value: "", label: t("bz_pd_allTypes") }}
            options={PRODUCT_TYPES.map((s) => ({ value: s, label: typeName(s), count: list.loaded ? typeCounts[s] ?? 0 : undefined }))} />
        </div>
        <FilterSearch label={t("bz_search")} value={query} onChange={setQuery} placeholder={t("bz_searchPh")} />
      </FilterBar>

      <BizProblem error={list.error} onRetry={() => void list.reload()} />
      {!list.loaded && list.loading ? <LoadingState label={t("loading")} />
        : list.loaded && list.items.length === 0 ? <EmptyState icon="box" title={filtered ? t("bz_noMatch") : t("bz_pd_empty")} action={filtered ? <Button size="sm" onClick={clear}>{t("ui_clear")}</Button> : undefined} />
        : list.loaded && view === "catalogue" ? (
          shown.length === 0 ? <EmptyState icon="filter" title={t("bz_noMatch")} action={<Button size="sm" onClick={clear}>{t("ui_clear")}</Button>} />
            : <ul className="ct-catalogue" aria-label={t("CT_pd_viewCatalogue")}>{shown.map(tile)}</ul>
        ) : list.loaded && (
          <ol className="bz-life" aria-label={t("bz_pd_lifecycle")}>
            {rail.map(({ key, items }) => (
              <li key={key} className={`bz-life-node bz-life-node--${key}${items.length === 0 ? " is-empty" : ""}`} aria-labelledby={`pd-st-${key}`}>
                <div className="bz-life-head"><span className="bz-life-marker" aria-hidden="true" /><h2 id={`pd-st-${key}`}>{stageName(key)}</h2><span className="au-tab-count">{items.length}</span></div>
                {items.length === 0 ? <p className="tk-empty bz-life-empty">{t("bz_pd_stageEmpty")}</p> : <div className="bz-grid">{items.map(card)}</div>}
              </li>))}
            {stage === "" && grouped.other.length > 0 && (
              <li className="bz-life-node"><div className="bz-life-head"><span className="bz-life-marker" aria-hidden="true" /><h2>{t("bz_cu_other")}</h2><span className="au-tab-count">{grouped.other.length}</span></div><div className="bz-grid">{grouped.other.map(card)}</div></li>)}
          </ol>
        )}
      <BeyondCap capped={list.capped} loaded={list.items.length} onMore={() => setCap((c) => c + CAP)} />

      {selected && (
        <Drawer open onClose={() => setOpenId(null)} size="lg" title={selected.name} closeLabel={t("ui_closePanel")}
          subtitle={<><Badge tone={STAGE_TONE[selected.status] ?? "neutral"}>{stageName(selected.status)}</Badge><Badge tone="accent">{typeName(selected.product_type)}</Badge><bdi dir="ltr">#{selected.id}</bdi></>}
          footer={mode === "view" ? (canEdit || canDelete) ? <>
            {canDelete && <Button variant="danger" onClick={() => setConfirmDel(selected)}>{t("bz_delete")}</Button>}
            {canEdit && <Button variant="primary" onClick={() => beginEdit(selected)}>{t("bz_edit")}</Button>}
          </> : undefined : <>
            <Button onClick={() => setMode("view")} disabled={save.busy}>{t("cancel")}</Button>
            <Button variant="primary" type="submit" form="pd-edit-form" loading={save.busy} disabled={editForm.name.trim().length < 2}>{save.busy ? t("bz_saving") : t("bz_saveChanges")}</Button>
          </>}>
          {mode === "view" ? (
            <>
              <BizProblem error={del.error} />
              <section className="au-block" aria-labelledby="pd-life-h">
                <h3 id="pd-life-h">{t("bz_pd_lifecycle")}</h3>
                <ol className="tk-steps">{PRODUCT_STAGES.map((s) => {
                  const cur = PRODUCT_STAGES.indexOf(selected.status as (typeof PRODUCT_STAGES)[number]), i = PRODUCT_STAGES.indexOf(s);
                  return <li key={s} className={i < cur ? "is-done" : i === cur ? "is-current" : ""} aria-current={i === cur ? "step" : undefined}>{stageName(s)}</li>;
                })}</ol>
              </section>
              <section className="au-block" aria-labelledby="pd-desc"><h3 id="pd-desc">{t("description")}</h3><p style={{ margin: 0, whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{selected.description || t("bz_pj_noDesc")}</p></section>
              <dl className="au-kv">
                <dt>{t("bz_pd_type")}</dt><dd>{typeName(selected.product_type)}</dd>
                <dt>{t("bz_pd_price")}</dt><dd>{priceText(selected.monthly_price) ? <><Ltr>{priceText(selected.monthly_price)}</Ltr> <span className="au-note">{t("bz_pd_priceNote")}</span></> : t("bz_pd_noPrice")}</dd>
                {selected.created_at && <><dt>{t("createdAt")}</dt><dd>{formatDate(lang, selected.created_at)}</dd></>}
                <dt>{t("bz_id")}</dt><dd><Ltr mono>{selected.id}</Ltr></dd>
              </dl>
              {!canEdit && <p className="au-note"><Icon name="lock" size={14} /> {t("bz_noRight")}</p>}
            </>
          ) : (
            <form id="pd-edit-form" onSubmit={submitEdit} className="au-stack">
              <p className="au-note">{t("bz_editHint")}</p>
              <Input label={t("bz_pd_name")} value={editForm.name} onChange={(e) => setEditForm((f) => ({ ...f, name: e.target.value }))} required minLength={2} maxLength={200} hint={t("bz_minTwo")} />
              <div className="au-field"><label htmlFor="pd-edit-type">{t("bz_pd_type")}</label>
                <select id="pd-edit-type" className="au-select au-select--field" value={editForm.product_type} onChange={(e) => setEditForm((f) => ({ ...f, product_type: e.target.value }))}>
                  {PRODUCT_TYPES.map((s) => <option key={s} value={s}>{typeName(s)}</option>)}</select></div>
              <div className="au-field"><label htmlFor="pd-edit-desc">{t("description")}</label>
                <textarea id="pd-edit-desc" className="au-textarea" value={editForm.description} onChange={(e) => setEditForm((f) => ({ ...f, description: e.target.value }))} maxLength={5000} /></div>
              <div className="au-field"><label htmlFor="pd-edit-stage">{t("bz_pd_stage")}</label>
                <select id="pd-edit-stage" className="au-select au-select--field" value={editForm.status} onChange={(e) => setEditForm((f) => ({ ...f, status: e.target.value }))}>
                  {PRODUCT_STAGES.map((s) => <option key={s} value={s}>{stageName(s)}</option>)}</select></div>
              <BizProblem error={save.error} />
            </form>
          )}
        </Drawer>
      )}

      <Drawer open={newOpen} onClose={() => setNewOpen(false)} title={t("bz_pd_new")} closeLabel={t("ui_closePanel")}
        footer={<>
          <Button onClick={() => setNewOpen(false)}>{t("cancel")}</Button>
          <Button variant="primary" type="submit" form="pd-new-form" loading={create.busy} disabled={!canCreate || form.name.trim().length < 2}>{create.busy ? t("bz_saving") : t("bz_save")}</Button>
        </>}>
        <form id="pd-new-form" onSubmit={submitNew} className="au-stack">
          <Input label={t("bz_pd_name")} value={form.name} onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))} required minLength={2} maxLength={200} hint={t("bz_minTwo")} />
          <div className="au-field"><label htmlFor="pd-new-type">{t("bz_pd_type")}</label>
            <select id="pd-new-type" className="au-select au-select--field" value={form.product_type} onChange={(e) => setForm((f) => ({ ...f, product_type: e.target.value }))}>
              {PRODUCT_TYPES.map((s) => <option key={s} value={s}>{typeName(s)}</option>)}</select></div>
          <div className="au-field"><label htmlFor="pd-new-desc">{t("description")}</label>
            <textarea id="pd-new-desc" className="au-textarea" value={form.description} onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))} maxLength={5000} /></div>
          <div className="au-field"><label htmlFor="pd-new-stage">{t("bz_pd_stage")}</label>
            <select id="pd-new-stage" className="au-select au-select--field" value={form.status} onChange={(e) => setForm((f) => ({ ...f, status: e.target.value }))}>
              {PRODUCT_STAGES.map((s) => <option key={s} value={s}>{stageName(s)}</option>)}</select></div>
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

export default function ProductsPage() {
  return <RequirePermission permission="projects.read"><ProductsView /></RequirePermission>;
}
