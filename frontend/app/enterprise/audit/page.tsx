"use client";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Badge } from "../../_design-system/components/Badge";
import { Button } from "../../_design-system/components/Button";
import { Drawer } from "../../_design-system/components/Drawer";
import { FilterBar, FilterSearch, FilterSelect } from "../../_design-system/components/FilterBar";
import { Icon } from "../../_design-system/components/Icon";
import type { IconName } from "../../_design-system/components/Icon";
import { KeyValueList } from "../../_design-system/components/KeyValueList";
import { SkeletonGroup } from "../../_design-system/components/Skeleton";
import { StatusPill } from "../../_design-system/components/StatusPill";
import { EmptyState } from "../../_design-system/components/States";
import { TabPanel, Tabs, useTabsId } from "../../_design-system/components/Tabs";
import { localDateTime } from "../_governance/format";
import "../_governance/governance.css";
import { orgPath } from "../_lib/api-client";
import {
  NO_AUDIT_FILTERS, VERIFY_TONE, activeFilterCount, auditOptions, auditTone, categoryOf, filterAudit, groupByDay, verifyState,
} from "../_lib/audit-logic";
import type { AuditFilters, VerifyState } from "../_lib/audit-logic";
import { Ltr, UserRef } from "../_lib/centre-ui";
import { dirOf, localeOf } from "../_lib/i18n";
import type { Lang } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import { clockTime, daysAgo } from "../_lib/time";
import type { AuditEvent, AuditVerifyResult, Page } from "../_lib/types";
import { PageHeader, ProblemAlert, RequirePermission } from "../_lib/ui";
import { usePagedList } from "../_lib/use-paged-list";

/** Day heading: Today / Yesterday, otherwise the long local date in the UI language. */
function dayLabel(t: (k: string) => string, lang: Lang, key: string, now: Date): string {
  if (key === "unknown") return "—";
  const [y, m, d] = key.split("-").map(Number);
  const date = new Date(y, m - 1, d);
  const ago = daysAgo(date.toISOString(), now);
  if (ago === 0) return t("ad_today");
  if (ago === 1) return t("ad_yesterday");
  return new Intl.DateTimeFormat(localeOf(lang), { weekday: "long", year: "numeric", month: "long", day: "numeric" }).format(date);
}

const INTEGRITY_ICON: Record<VerifyState, IconName> = { idle: "info", busy: "refresh", intact: "verify", broken: "alert", failed: "alert" };

function AuditView() {
  const { t, lang, client, orgId } = useSession();
  const dir = dirOf(lang);
  const tabsId = useTabsId();
  const fetchPage = useCallback((cursor: string | null) =>
    client.get<Page<AuditEvent>>(orgPath(orgId as number, "/audit-events"), { query: { limit: 50, cursor } }), [client, orgId]);
  const list = usePagedList<AuditEvent>(fetchPage, orgId !== null);
  const [verify, setVerify] = useState<AuditVerifyResult | null>(null);
  const [verifiedAt, setVerifiedAt] = useState<string | null>(null);
  const [vBusy, setVBusy] = useState(false); const [vErr, setVErr] = useState<Error | null>(null);
  const [f, setF] = useState<AuditFilters>(NO_AUDIT_FILTERS);
  const [openId, setOpenId] = useState<string | number | null>(null);
  const [tab, setTab] = useState("summary");
  const set = (k: keyof AuditFilters) => (v: string) => setF((p) => ({ ...p, [k]: v }));

  // deep link from other centres: /enterprise/audit?q=<resource id or action> pre-fills the search (additive; the route is unchanged)
  useEffect(() => { const q = new URLSearchParams(window.location.search).get("q"); if (q) setF((p) => ({ ...p, query: q })); }, []);
  // a verification result belongs to one organisation: never carry it over to another
  useEffect(() => { setVerify(null); setVerifiedAt(null); setVErr(null); setOpenId(null); }, [orgId]);

  async function runVerify() {
    setVBusy(true); setVErr(null); setVerify(null); setVerifiedAt(null);
    try { setVerify(await client.get<AuditVerifyResult>(orgPath(orgId as number, "/audit-events/verify"))); setVerifiedAt(new Date().toISOString()); }
    catch (e) { setVErr(e as Error); } finally { setVBusy(false); }
  }

  const opts = useMemo(() => auditOptions(list.items), [list.items]);
  const shown = useMemo(() => filterAudit(list.items, f), [list.items, f]);
  const days = useMemo(() => groupByDay(shown), [shown]);
  const now = useMemo(() => new Date(), [list.items]); // eslint-disable-line react-hooks/exhaustive-deps
  const active = activeFilterCount(f);
  const selected = openId !== null ? list.items.find((e) => e.id === openId) ?? null : null;
  const opt = (xs: string[], label?: (x: string) => string) => xs.map((x) => ({ value: x, label: label ? label(x) : x }));
  const integrity = verifyState(vBusy, verify, vErr);
  const actor = (e: AuditEvent) => (e.actor_user_id === null ? t("ad_systemActor") : <UserRef id={e.actor_user_id} />);
  const target = (e: AuditEvent) => (e.target_type ? <Ltr mono>{e.target_type}{e.target_id && ` / ${e.target_id}`}</Ltr> : t("GV_none"));

  return (
    <div className="gv-page">
      <PageHeader title={t("nav_audit")} description={t("ad_subtitle")}>
        <Button onClick={() => void list.reload()} loading={list.loading && list.loaded} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
      </PageHeader>

      <section className={`gv-integrity gv-integrity--${VERIFY_TONE[integrity]}`} aria-label={t("GV_int_label")}>
        <div className="gv-integrity-body" role="status" aria-live="polite">
          <StatusPill tone={VERIFY_TONE[integrity]} icon={INTEGRITY_ICON[integrity]} label={t("GV_int_label")} />
          <strong>{t(`GV_int_${integrity}`)}</strong>
          {integrity === "idle" && <p>{t("ad_verifyIdle")}</p>}
          {integrity === "failed" && <p>{t("GV_int_failedBody")}</p>}
          {verify && integrity === "intact" && <p>{t("verifyValid", { n: verify.checked })}{" "}
            {[verify.sealed !== undefined ? t("ad_sealed", { v: verify.sealed ? t("ad_yes") : t("ad_no") }) : "", verify.last_seq != null ? t("ad_lastSeq", { n: verify.last_seq }) : "", verify.keyed_since_seq != null ? t("ad_keyedSince", { n: verify.keyed_since_seq }) : ""].filter(Boolean).join(" · ")}</p>}
          {verify && integrity === "broken" && <p>{t("verifyInvalid", { seq: verify.first_invalid_seq ?? "?", n: verify.checked })}{verify.reason && <> {t("verifyReason")}: <Ltr mono>{verify.reason}</Ltr></>}</p>}
          {verifiedAt && <p className="au-note">{t("GV_int_checkedAt", { at: localDateTime(localeOf(lang), verifiedAt) })}</p>}
          <p className="au-note">{t("verifyNote")}</p>
        </div>
        <Button variant="primary" onClick={runVerify} loading={vBusy} icon={<Icon name="verify" size={16} />}>{vBusy ? t("verifying") : t("verifyChain")}</Button>
      </section>
      <ProblemAlert error={vErr} />

      <FilterBar label={t("ui_filters")} summary={list.loaded ? t("ui_showing", { n: shown.length, m: list.items.length }) : undefined}
        actions={active > 0 ? <Button size="sm" variant="ghost" onClick={() => setF(NO_AUDIT_FILTERS)}>{t("ui_clear")} ({active})</Button> : undefined}>
        <FilterSelect label={t("ad_fCategory")} allLabel={t("ui_all")} value={f.category} onChange={set("category")} options={opt(opts.categories)} />
        <FilterSelect label={t("ad_fAction")} allLabel={t("ui_all")} value={f.action} onChange={set("action")} options={opt(opts.actions)} />
        <FilterSelect label={t("ad_fActor")} allLabel={t("ui_all")} value={f.actor} onChange={set("actor")} options={opt(opts.actors, (x) => (x === "system" ? t("ad_systemActor") : `#${x}`))} />
        <FilterSelect label={t("ad_fResource")} allLabel={t("ui_all")} value={f.resource} onChange={set("resource")} options={opt(opts.resources)} />
        <FilterSearch label={t("ad_search")} value={f.query} onChange={set("query")} placeholder={t("ui_searchPh")} />
      </FilterBar>
      {list.loaded && (
        <div className="au-banner au-banner--info" role="note"><Icon name="filter" /><div><strong>{t("GV_clientFilter_title")}</strong>
          <small>{t("GV_clientFilter_body", { n: list.items.length })}{!list.next ? ` ${t("GV_clientFilter_all")}` : ""}</small></div></div>
      )}

      <ProblemAlert error={list.error} onRetry={() => void list.reload()} />
      {!list.loaded && list.loading ? <SkeletonGroup label={t("loading")} lines={6} />
        : list.loaded && list.items.length === 0 ? <EmptyState icon="audit" title={t("ad_empty")} />
        : list.loaded && shown.length === 0 ? <EmptyState icon="filter" title={t("ad_emptyFiltered")} action={<Button size="sm" onClick={() => setF(NO_AUDIT_FILTERS)}>{t("ui_clear")}</Button>} />
        : days.map((g) => (
          <section key={g.key} className="gv-day" aria-labelledby={`ad-day-${g.key}`}>
            <h2 id={`ad-day-${g.key}`}>{dayLabel(t, lang, g.key, now)}<small>{t("ad_events", { n: g.items.length })}</small></h2>
            <ul className="gv-events">
              {g.items.map((e) => (
                <li key={e.id}>
                  <button type="button" className={`gv-event gv-event--${auditTone(e.action)}`} aria-current={openId === e.id ? "true" : undefined}
                    aria-haspopup="dialog" onClick={() => { setOpenId(e.id); setTab("summary"); }}>
                    <span><span className="gv-k">{t("GV_colTime")}</span><bdi dir="ltr">{clockTime(e.occurred_at)}</bdi></span>
                    <span><span className="gv-k">{t("GV_colAction")}</span><bdi dir="ltr" className="gv-event-action">{e.action}</bdi></span>
                    <span><span className="gv-k">{t("GV_colActor")}</span>{actor(e)}</span>
                    <span><span className="gv-k">{t("GV_colTarget")}</span>{target(e)}</span>
                    <span className="gv-event-seq"><span className="gv-k">{t("GV_colSeq")}</span><bdi dir="ltr">#{e.seq}</bdi><span className="au-sr-only"> {t("GV_view")}</span></span>
                  </button>
                </li>
              ))}
            </ul>
          </section>
        ))}
      {list.items.length > 0 && (
        <div className="au-loadmore">
          <span role="status">{t("ui_showing", { n: shown.length, m: list.items.length })}{!list.next ? ` · ${t("endOfList")}` : ""}</span>
          {list.next && <Button size="sm" onClick={list.loadMore} loading={list.loading}>{list.loading ? t("loading") : t("GV_loadOlder")}</Button>}
        </div>
      )}

      {selected && (
        <Drawer open onClose={() => setOpenId(null)} size="lg" title={t("ad_eventTitle", { seq: selected.seq })} closeLabel={t("ui_closePanel")}
          subtitle={<><Badge tone={auditTone(selected.action)}>{categoryOf(selected.action)}</Badge> <Ltr mono>{selected.action}</Ltr></>}>
          <Tabs idBase={tabsId} dir={dir} label={t("ui_tabsLabel")} value={tab} onChange={setTab}
            tabs={[{ id: "summary", label: t("ad_tabSummary") }, { id: "payload", label: t("ad_tabPayload") }, { id: "chain", label: t("ad_tabChain") }]} />
          <TabPanel idBase={tabsId} id="summary" active={tab === "summary"}>
            <KeyValueList emptyLabel={t("GV_none")} items={[
              { id: "seq", label: t("seq"), value: <Ltr mono>{selected.seq}</Ltr> },
              { id: "when", label: t("ad_when"), value: <>{localDateTime(localeOf(lang), selected.occurred_at)} <span className="au-note">({t("ui_localTime")})</span></> },
              { id: "action", label: t("action"), value: <Ltr mono>{selected.action}</Ltr> },
              { id: "actor", label: t("actor"), value: actor(selected) },
              { id: "target", label: t("ad_resource"), value: target(selected) },
              { id: "cid", label: t("correlationId"), value: selected.correlation_id ? <Ltr mono>{selected.correlation_id}</Ltr> : null },
            ]} />
          </TabPanel>
          <TabPanel idBase={tabsId} id="payload" active={tab === "payload"}>
            {Object.keys(selected.details ?? {}).length === 0 ? <p className="au-note">{t("ad_noDetails")}</p> : <pre className="au-pre" dir="ltr">{JSON.stringify(selected.details, null, 2)}</pre>}
            <p className="au-note">{t("ui_copyNote")}</p>
          </TabPanel>
          <TabPanel idBase={tabsId} id="chain" active={tab === "chain"}>
            <KeyValueList emptyLabel={t("GV_none")} items={[
              { id: "iso", label: t("ad_occurredIso"), value: <Ltr mono>{selected.occurred_at}</Ltr> },
              { id: "hash", label: t("ad_eventHash"), value: <Ltr mono>{selected.event_hash}</Ltr> },
              { id: "prev", label: t("ad_prevHash"), value: <Ltr mono>{selected.prev_hash}</Ltr> },
            ]} />
            <p className="au-note">{t("ad_chainNote")}</p>
          </TabPanel>
        </Drawer>
      )}
    </div>
  );
}

export default function AuditPage() {
  return <RequirePermission permission="audit.read"><AuditView /></RequirePermission>;
}
