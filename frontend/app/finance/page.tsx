"use client";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Badge } from "../_design-system/components/Badge";
import { Button } from "../_design-system/components/Button";
import { Drawer } from "../_design-system/components/Drawer";
import { Input } from "../_design-system/components/Field";
import { FilterBar, FilterChips, FilterSearch } from "../_design-system/components/FilterBar";
import { Icon } from "../_design-system/components/Icon";
import { EmptyState, LoadingState } from "../_design-system/components/States";
import { useToast } from "../_design-system/components/Toast";
import { companyPath } from "../enterprise/_lib/api-client";
import { BizProblem, Money } from "../enterprise/_lib/biz-ui";
import { canBiz, filterEntriesByType, isCurrencyCode, knownCurrencies, summariseCurrencies, toMinorUnits } from "../enterprise/_lib/business-logic";
import type { CurrencyTotals, FinanceEntry } from "../enterprise/_lib/business-logic";
import { formatDate, formatNumber } from "../enterprise/_lib/i18n";
import { useSession } from "../enterprise/_lib/session";
import { PageHeader, RequirePermission } from "../enterprise/_lib/ui";
import { useAction } from "../enterprise/_lib/use-action";
import { useOffsetList } from "../enterprise/_lib/use-offset-list";
import type { OffsetPage } from "../enterprise/_lib/use-offset-list";

const PAGE = 100, CAP = 2000;
interface FinancePageData extends OffsetPage<FinanceEntry> { totals_by_currency?: Record<string, CurrencyTotals> }
type Form = { entry_type: string; description: string; amount: string; currency: string; category: string };
const EMPTY: Form = { entry_type: "income", description: "", amount: "", currency: "USD", category: "general" };

function useDebounced<T>(value: T, ms = 350): T {
  const [v, setV] = useState(value);
  useEffect(() => { const id = setTimeout(() => setV(value), ms); return () => clearTimeout(id); }, [value, ms]);
  return v;
}

function FinanceView() {
  const { t, lang, client, orgId, role } = useSession();
  const toast = useToast();
  const [currency, setCurrency] = useState("");
  const [type, setType] = useState("");
  const [query, setQuery] = useState("");
  const search = useDebounced(query.trim());

  const fetchPage = useCallback((offset: number) =>
    client.get<FinancePageData>(companyPath(orgId as number, "/finance"), { query: { limit: PAGE, offset, currency, search } }), [client, orgId, currency, search]);
  const list = useOffsetList<FinanceEntry, FinancePageData>(fetchPage, orgId !== null, { auto: false, cap: CAP });

  const [currencies, setCurrencies] = useState<string[]>([]);
  useEffect(() => { if (list.loaded) setCurrencies((prev) => knownCurrencies(prev, list.meta?.totals_by_currency, list.items)); }, [list.loaded, list.meta, list.items]);

  const [newOpen, setNewOpen] = useState(false);
  const [form, setForm] = useState<Form>(EMPTY);
  const [formErr, setFormErr] = useState("");
  const create = useAction();
  const canCreate = canBiz(role, "finance", "create");

  const summaries = useMemo(() => summariseCurrencies(list.meta?.totals_by_currency), [list.meta]);
  const shown = useMemo(() => filterEntriesByType(list.items, type), [list.items, type]);
  const filtered = currency !== "" || type !== "" || query.trim() !== "";
  const clear = () => { setCurrency(""); setType(""); setQuery(""); };

  async function submitNew(e: React.FormEvent) {
    e.preventDefault(); if (create.busy || orgId === null) return;
    const minor = toMinorUnits(form.amount);
    if (minor === null) { setFormErr(t("bz_fn_badAmount")); return; }
    if (!isCurrencyCode(form.currency)) { setFormErr(t("bz_fn_badCurrency")); return; }
    setFormErr("");
    // same body the classic form sent: entry_type, description, amount_minor = round(amount * 100), currency, category
    const body = { entry_type: form.entry_type, description: form.description, amount_minor: minor, currency: form.currency, category: form.category };
    const ok = await create.run(() => client.post(companyPath(orgId, "/finance"), { body }));
    if (ok === undefined) return;
    toast.push("success", t("bz_fn_created")); setForm(EMPTY); setNewOpen(false); void list.reload();
  }

  return (
    <>
      <PageHeader title={t("nav_finance")} description={t("bz_fn_sub")}>
        <Button onClick={() => void list.reload()} loading={list.loading && list.loaded} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
        {canCreate && <Button variant="primary" icon={<Icon name="plus" size={16} />} onClick={() => { setNewOpen(true); create.clear(); setFormErr(""); }}>{t("bz_fn_new")}</Button>}
      </PageHeader>

      <section className="bz-fin-sum" aria-labelledby="fn-sum-h">
        <div className="au-sectionhead"><div><h2 id="fn-sum-h">{t("bz_fn_summaryTitle")}</h2><p>{t("bz_fn_summaryNote")}</p></div></div>
        {!list.loaded ? (list.loading ? <LoadingState label={t("loading")} /> : null)
          : summaries.length === 0 ? <p className="au-note">{t("bz_fn_noSummary")}</p>
          : (
            <div className="bz-cur-grid">
              {summaries.map((s) => (
                <article key={s.currency} className="bz-cur" aria-label={s.currency}>
                  <header className="bz-cur-head"><Badge tone="accent"><bdi dir="ltr">{s.currency}</bdi></Badge><span className="au-note">{t("bz_fn_net")}</span></header>
                  <div className={`bz-cur-net${s.net_minor < 0 ? " is-neg" : ""}`}><Money minor={s.net_minor} currency={s.currency} /></div>
                  <div className="bz-split" role="img" aria-label={`${t("bz_fn_income")}: ${s.income_minor}, ${t("bz_fn_expense")}: ${s.expense_minor}`}>
                    <span className="bz-split-in" style={{ flexGrow: Math.max(s.income_minor, 0) }} /><span className="bz-split-out" style={{ flexGrow: Math.max(s.expense_minor, 0) }} />
                  </div>
                  <dl className="bz-cur-rows">
                    <dt><span className="bz-dot bz-dot--in" aria-hidden="true" />{t("bz_fn_income")}</dt><dd><Money minor={s.income_minor} currency={s.currency} /></dd>
                    <dt><span className="bz-dot bz-dot--out" aria-hidden="true" />{t("bz_fn_expense")}</dt><dd><Money minor={s.expense_minor} currency={s.currency} /></dd>
                  </dl>
                  <p className="au-note">{s.expensePct === null ? t("bz_fn_noIncome") : `${t("bz_fn_share")}: ${formatNumber(lang, s.expensePct)}%`}</p>
                </article>))}
            </div>)}
        {list.loaded && summaries.length > 0 && <p className="au-note">{t("bz_fn_unitNote")}</p>}
      </section>

      <FilterBar label={t("ui_filters")} summary={list.loaded ? <>{t("bz_fn_entries", { n: formatNumber(lang, list.total) })} · {t("bz_loadedOfTotal", { n: formatNumber(lang, list.items.length), m: formatNumber(lang, list.total) })} · {t("bz_fn_typeClientNote")}</> : undefined}
        actions={filtered ? <Button size="sm" variant="ghost" onClick={clear}>{t("ui_clear")}</Button> : undefined}>
        {currencies.length > 0 && <div className="au-filter">
          <FilterChips label={t("bz_fn_currencyFilter")} value={currency} onChange={setCurrency} allLabel={{ value: "", label: t("ui_all") }} options={currencies.map((c) => ({ value: c, label: c }))} />
        </div>}
        <div className="au-filter">
          <FilterChips label={t("bz_fn_typeFilter")} value={type} onChange={setType} allLabel={{ value: "", label: t("ui_all") }}
            options={[{ value: "income", label: t("bz_fn_income") }, { value: "expense", label: t("bz_fn_expense") }]} />
        </div>
        <FilterSearch label={t("bz_search")} value={query} onChange={setQuery} placeholder={t("bz_searchPh")} />
      </FilterBar>

      <BizProblem error={list.error} onRetry={() => void list.reload()} />
      <section aria-labelledby="fn-ledger-h">
        <div className="au-sectionhead"><div><h2 id="fn-ledger-h">{t("bz_fn_ledger")}</h2><p>{t("bz_fn_readonly")}</p></div></div>
        {!list.loaded && list.loading ? <LoadingState label={t("loading")} />
          : list.loaded && list.items.length === 0 ? <EmptyState icon="finance" title={filtered ? t("bz_noMatch") : t("bz_fn_empty")} action={filtered ? <Button size="sm" onClick={clear}>{t("ui_clear")}</Button> : undefined} />
          : list.loaded && shown.length === 0 ? <EmptyState icon="filter" title={t("bz_noMatch")} action={<Button size="sm" onClick={clear}>{t("ui_clear")}</Button>} />
          : list.loaded && (
            <div className="au-table-wrap" role="region" aria-label={t("bz_fn_ledger")} tabIndex={0}>
              <table className="au-table au-table--stack bz-ledger">
                <caption className="au-sr-only">{t("bz_fn_ledger")}</caption>
                <thead><tr><th scope="col">{t("bz_fn_date")}</th><th scope="col">{t("bz_fn_desc")}</th><th scope="col">{t("bz_fn_category")}</th><th scope="col" className="bz-num">{t("bz_fn_incomeCol")}</th><th scope="col" className="bz-num">{t("bz_fn_expenseCol")}</th></tr></thead>
                <tbody>{shown.map((x) => (
                  <tr key={x.id} className={x.entry_type === "expense" ? "is-out" : "is-in"}>
                    <td><span className="au-cell-label">{t("bz_fn_date")}</span>{formatDate(lang, x.entry_date)}</td>
                    <td><strong>{x.description}</strong> <span className="muted"><bdi dir="ltr">#{x.id}</bdi></span></td>
                    <td><span className="au-cell-label">{t("bz_fn_category")}</span>{x.category || "—"}</td>
                    <td className="bz-num"><span className="au-cell-label">{t("bz_fn_incomeCol")}</span>{x.entry_type === "income" ? <span className="bz-in"><Money minor={x.amount_minor} currency={x.currency} sign /></span> : <span className="muted">—</span>}</td>
                    <td className="bz-num"><span className="au-cell-label">{t("bz_fn_expenseCol")}</span>{x.entry_type === "expense" ? <span className="bz-out"><Money minor={-x.amount_minor} currency={x.currency} /></span> : <span className="muted">—</span>}</td>
                  </tr>))}</tbody>
              </table>
            </div>
          )}
        {list.items.length > 0 && (
          <div className="au-loadmore">
            <span role="status">{t("bz_loadedOfTotal", { n: formatNumber(lang, list.items.length), m: formatNumber(lang, list.total) })}</span>
            {list.more && <Button size="sm" onClick={list.loadMore} loading={list.loading}>{list.loading ? t("loading") : t("loadMore")}</Button>}
          </div>)}
      </section>

      <Drawer open={newOpen} onClose={() => setNewOpen(false)} title={t("bz_fn_new")} closeLabel={t("ui_closePanel")}
        footer={<>
          <Button onClick={() => setNewOpen(false)}>{t("cancel")}</Button>
          <Button variant="primary" type="submit" form="fn-new-form" loading={create.busy} disabled={!canCreate || form.description.trim().length < 2 || form.amount.trim() === ""}>{create.busy ? t("bz_saving") : t("bz_save")}</Button>
        </>}>
        <form id="fn-new-form" onSubmit={submitNew} className="au-stack">
          <div className="au-field"><label htmlFor="fn-type">{t("bz_fn_type")}</label>
            <select id="fn-type" className="au-select au-select--field" value={form.entry_type} onChange={(e) => setForm((f) => ({ ...f, entry_type: e.target.value }))}>
              <option value="income">{t("bz_fn_income")}</option><option value="expense">{t("bz_fn_expense")}</option></select></div>
          <Input label={t("bz_fn_desc")} value={form.description} onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))} required minLength={2} maxLength={300} hint={t("bz_minTwo")} />
          <Input label={t("bz_fn_amount")} type="number" inputMode="decimal" dir="ltr" min="0.01" step="0.01" value={form.amount} onChange={(e) => setForm((f) => ({ ...f, amount: e.target.value }))} required hint={t("bz_fn_amountHint")} />
          <Input label={t("bz_fn_currency")} dir="ltr" value={form.currency} onChange={(e) => setForm((f) => ({ ...f, currency: e.target.value }))} required minLength={3} maxLength={3} hint={t("bz_fn_currencyHint")} />
          <Input label={t("bz_fn_category")} value={form.category} onChange={(e) => setForm((f) => ({ ...f, category: e.target.value }))} maxLength={100} />
          {formErr && <div className="ent-alert ent-alert-error" role="alert">{formErr}</div>}
          <BizProblem error={create.error} />
        </form>
      </Drawer>
    </>
  );
}

export default function FinancePage() {
  return <RequirePermission permission="finance.read"><FinanceView /></RequirePermission>;
}
