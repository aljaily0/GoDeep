"use client";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Button } from "../_design-system/components/Button";
import { Drawer } from "../_design-system/components/Drawer";
import { Input } from "../_design-system/components/Field";
import { FilterBar, FilterChips, FilterSearch } from "../_design-system/components/FilterBar";
import { Icon } from "../_design-system/components/Icon";
import { EmptyState, LoadingState } from "../_design-system/components/States";
import { useToast } from "../_design-system/components/Toast";
import { companyPath } from "../enterprise/_lib/api-client";
import { BizProblem, Money } from "../enterprise/_lib/biz-ui";
import { BeyondCap, CenterHeader } from "../enterprise/_centers/CenterShell";
import { ledgerMonths } from "../enterprise/_centers/figures";
import { canBiz, filterEntriesByType, isCurrencyCode, knownCurrencies, summariseCurrencies, toMinorUnits } from "../enterprise/_lib/business-logic";
import type { CurrencyTotals, FinanceEntry } from "../enterprise/_lib/business-logic";
import { formatDate, formatNumber, localeOf } from "../enterprise/_lib/i18n";
import { useSession } from "../enterprise/_lib/session";
import { RequirePermission } from "../enterprise/_lib/ui";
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
  const { t, lang, client, orgId, can } = useSession();
  const toast = useToast();
  const [currency, setCurrency] = useState("");
  const [type, setType] = useState("");
  const [query, setQuery] = useState("");
  const search = useDebounced(query.trim());

  const fetchPage = useCallback((offset: number) =>
    client.get<FinancePageData>(companyPath(orgId as number, "/finance"), { query: { limit: PAGE, offset, currency, search } }), [client, orgId, currency, search]);
  const [cap, setCap] = useState(CAP);
  const list = useOffsetList<FinanceEntry, FinancePageData>(fetchPage, orgId !== null, { auto: false, cap });

  const [currencies, setCurrencies] = useState<string[]>([]);
  useEffect(() => { if (list.loaded) setCurrencies((prev) => knownCurrencies(prev, list.meta?.totals_by_currency, list.items)); }, [list.loaded, list.meta, list.items]);

  const [newOpen, setNewOpen] = useState(false);
  const [form, setForm] = useState<Form>(EMPTY);
  const [formErr, setFormErr] = useState("");
  const create = useAction();
  const canCreate = canBiz(can, "finance", "create");

  const summaries = useMemo(() => summariseCurrencies(list.meta?.totals_by_currency), [list.meta]);
  const shown = useMemo(() => filterEntriesByType(list.items, type), [list.items, type]);
  const filtered = currency !== "" || type !== "" || query.trim() !== "";
  const clear = () => { setCurrency(""); setType(""); setQuery(""); };
  const months = useMemo(() => ledgerMonths(shown), [shown]);
  const monthName = (m: string) => m === "" ? t("CT_fn_undated") : new Intl.DateTimeFormat(localeOf(lang), { month: "long", year: "numeric" }).format(new Date(Number(m.slice(0, 4)), Number(m.slice(5)) - 1, 1));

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
      <CenterHeader title={t("nav_finance")} purpose={t("bz_fn_sub")} figuresLabel={t("CT_figures")}
        figures={list.loaded ? [
          { id: "entries", label: t("CT_fn_entries"), value: formatNumber(lang, list.total) },
          { id: "cur", label: t("CT_fn_currencies"), value: formatNumber(lang, summaries.length), foot: t("CT_fn_neverMerged") },
        ] : undefined}>
        <Button onClick={() => void list.reload()} loading={list.loading && list.loaded} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
        {canCreate && <Button variant="primary" icon={<Icon name="plus" size={16} />} onClick={() => { setNewOpen(true); create.clear(); setFormErr(""); }}>{t("bz_fn_new")}</Button>}
      </CenterHeader>

      <section aria-labelledby="fn-sum-h">
        <div className="au-sectionhead"><div><h2 id="fn-sum-h">{t("bz_fn_summaryTitle")}</h2><p>{t("bz_fn_summaryNote")}</p></div></div>
        {!list.loaded ? (list.loading ? <LoadingState label={t("loading")} /> : null)
          : summaries.length === 0 ? <p className="au-note">{t("bz_fn_noSummary")}</p>
          : (
            <div className="ct-statements">
              {summaries.map((s) => (
                <article key={s.currency} className="ct-statement" aria-labelledby={`fn-st-${s.currency}`}>
                  <h3 id={`fn-st-${s.currency}`}>{t("CT_fn_statement")} <bdi dir="ltr">{s.currency}</bdi></h3>
                  <dl>
                    <dt>{t("bz_fn_income")}</dt><dd><Money minor={s.income_minor} currency={s.currency} /></dd>
                    <dt>{t("bz_fn_expense")}</dt><dd><Money minor={s.expense_minor} currency={s.currency} /></dd>
                    <dt className="ct-total">{t("bz_fn_net")}</dt><dd className={`ct-total${s.net_minor < 0 ? " is-neg" : ""}`}><Money minor={s.net_minor} currency={s.currency} /></dd>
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
              <table className="au-table au-table--stack bz-ledger ct-ledger">
                <caption className="au-sr-only">{t("bz_fn_ledger")}</caption>
                <thead><tr><th scope="col">{t("bz_fn_date")}</th><th scope="col">{t("bz_fn_desc")}</th><th scope="col">{t("bz_fn_category")}</th><th scope="col" className="bz-num">{t("bz_fn_incomeCol")}</th><th scope="col" className="bz-num">{t("bz_fn_expenseCol")}</th></tr></thead>
                {months.map((m) => (
                  <tbody key={m.month || "undated"}>
                    <tr><th scope="rowgroup" colSpan={5}>{monthName(m.month)}</th></tr>
                    {m.entries.map((x) => (
                      <tr key={x.id} className={x.entry_type === "expense" ? "is-out" : "is-in"}>
                        <td><span className="au-cell-label">{t("bz_fn_date")}</span>{formatDate(lang, x.entry_date)}</td>
                        <td><strong>{x.description}</strong> <span className="muted"><bdi dir="ltr">#{x.id}</bdi></span></td>
                        <td><span className="au-cell-label">{t("bz_fn_category")}</span>{x.category || "—"}</td>
                        <td className="bz-num"><span className="au-cell-label">{t("bz_fn_incomeCol")}</span>{x.entry_type === "income" ? <span className="bz-in"><Money minor={x.amount_minor} currency={x.currency} sign /></span> : <span className="muted">—</span>}</td>
                        <td className="bz-num"><span className="au-cell-label">{t("bz_fn_expenseCol")}</span>{x.entry_type === "expense" ? <span className="bz-out"><Money minor={-x.amount_minor} currency={x.currency} /></span> : <span className="muted">—</span>}</td>
                      </tr>))}
                    {m.totals.map((s) => (
                      <tr key={s.currency} className="ct-subtotal">
                        <td colSpan={3}>{t("CT_fn_periodTotal")} <bdi dir="ltr">{s.currency}</bdi> · {t("bz_fn_net")}: <Money minor={s.net_minor} currency={s.currency} /></td>
                        <td className="bz-num"><span className="au-cell-label">{t("bz_fn_incomeCol")}</span><Money minor={s.income_minor} currency={s.currency} /></td>
                        <td className="bz-num"><span className="au-cell-label">{t("bz_fn_expenseCol")}</span><Money minor={-s.expense_minor} currency={s.currency} /></td>
                      </tr>))}
                  </tbody>))}
              </table>
            </div>
          )}
        {list.items.length > 0 && (
          <div className="au-loadmore">
            <span role="status">{t("bz_loadedOfTotal", { n: formatNumber(lang, list.items.length), m: formatNumber(lang, list.total) })}</span>
            {list.more && <Button size="sm" onClick={list.loadMore} loading={list.loading}>{list.loading ? t("loading") : t("loadMore")}</Button>}
          </div>)}
        {list.items.length > 0 && <p className="au-note">{t("CT_fn_periodNote")}</p>}
        <BeyondCap capped={list.capped} loaded={list.items.length} onMore={() => setCap((c) => c + CAP)} />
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
