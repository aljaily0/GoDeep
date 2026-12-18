"use client";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Badge } from "../../_design-system/components/Badge";
import { Button } from "../../_design-system/components/Button";
import { Drawer } from "../../_design-system/components/Drawer";
import { FilterBar, FilterSearch, FilterSelect } from "../../_design-system/components/FilterBar";
import { Icon } from "../../_design-system/components/Icon";
import { EmptyState, LoadingState } from "../../_design-system/components/States";
import { TabPanel, Tabs, useTabsId } from "../../_design-system/components/Tabs";
import { TimelineGroup, TimelineItem } from "../../_design-system/components/Timeline";
import { orgPath } from "../_lib/api-client";
import { NO_AUDIT_FILTERS, activeFilterCount, auditOptions, auditTone, categoryOf, filterAudit, groupByDay } from "../_lib/audit-logic";
import type { AuditFilters } from "../_lib/audit-logic";
import { ListFooter, Ltr, UserRef } from "../_lib/centre-ui";
import { localeOf } from "../_lib/i18n";
import type { Lang } from "../_lib/i18n";
import { dirOf } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import { clockTime, daysAgo, stamp } from "../_lib/time";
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

function Row({ label, children }: { label: string; children: React.ReactNode }) { return <><dt>{label}</dt><dd>{children}</dd></>; }

function AuditView() {
  const { t, lang, client, orgId } = useSession();
  const dir = dirOf(lang);
  const tabsId = useTabsId();
  const fetchPage = useCallback((cursor: string | null) =>
    client.get<Page<AuditEvent>>(orgPath(orgId as number, "/audit-events"), { query: { limit: 50, cursor } }), [client, orgId]);
  const list = usePagedList<AuditEvent>(fetchPage, orgId !== null);
  const [verify, setVerify] = useState<AuditVerifyResult | null>(null);
  const [vBusy, setVBusy] = useState(false); const [vErr, setVErr] = useState<Error | null>(null);
  const [f, setF] = useState<AuditFilters>(NO_AUDIT_FILTERS);
  const [openId, setOpenId] = useState<string | number | null>(null);
  const [tab, setTab] = useState("summary");
  const set = (k: keyof AuditFilters) => (v: string) => setF((p) => ({ ...p, [k]: v }));

  // deep link from other centres: /enterprise/audit?q=<resource id or action> pre-fills the search (additive; the route is unchanged)
  useEffect(() => { const q = new URLSearchParams(window.location.search).get("q"); if (q) setF((p) => ({ ...p, query: q })); }, []);

  async function runVerify() {
    setVBusy(true); setVErr(null); setVerify(null);
    try { setVerify(await client.get<AuditVerifyResult>(orgPath(orgId as number, "/audit-events/verify"))); }
    catch (e) { setVErr(e as Error); } finally { setVBusy(false); }
  }

  const opts = useMemo(() => auditOptions(list.items), [list.items]);
  const shown = useMemo(() => filterAudit(list.items, f), [list.items, f]);
  const days = useMemo(() => groupByDay(shown), [shown]);
  const now = useMemo(() => new Date(), [list.items]); // eslint-disable-line react-hooks/exhaustive-deps
  const active = activeFilterCount(f);
  const selected = openId !== null ? list.items.find((e) => e.id === openId) ?? null : null;
  const opt = (xs: string[], label?: (x: string) => string) => xs.map((x) => ({ value: x, label: label ? label(x) : x }));

  const verifyBanner = vBusy
    ? <div className="au-banner au-banner--info" role="status"><span className="au-spinner" aria-hidden="true" /><div><strong>{t("verifying")}</strong></div></div>
    : verify
      ? verify.valid
        ? <div className="au-banner au-banner--success" role="status"><Icon name="verify" /><div><strong>{t("verifyValid", { n: verify.checked })}</strong>
            <small>{[verify.sealed !== undefined ? t("ad_sealed", { v: verify.sealed ? t("ad_yes") : t("ad_no") }) : "", verify.last_seq != null ? t("ad_lastSeq", { n: verify.last_seq }) : "", verify.keyed_since_seq != null ? t("ad_keyedSince", { n: verify.keyed_since_seq }) : ""].filter(Boolean).join(" · ")}</small></div></div>
        : <div className="au-banner au-banner--error" role="alert"><Icon name="alert" /><div><strong>{t("verifyInvalid", { seq: verify.first_invalid_seq ?? "?", n: verify.checked })}</strong>
            {verify.reason && <small>{t("verifyReason")}: <Ltr mono>{verify.reason}</Ltr></small>}</div></div>
      : <div className="au-banner"><Icon name="info" /><div><strong>{t("ad_verifyTitle")}</strong><small>{t("ad_verifyIdle")}</small></div></div>;

  return (
    <>
      <PageHeader title={t("nav_audit")} description={t("ad_subtitle")}>
        <Button variant="primary" onClick={runVerify} loading={vBusy} icon={<Icon name="verify" size={16} />}>{vBusy ? t("verifying") : t("verifyChain")}</Button>
        <Button onClick={() => void list.reload()} loading={list.loading && list.loaded} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
      </PageHeader>

      <div className="ad-verify">
        {verifyBanner}
        <p className="au-note" style={{ marginTop: 8 }}>{t("verifyNote")}</p>
        <ProblemAlert error={vErr} />
      </div>

      <FilterBar label={t("ui_filters")} summary={list.loaded ? t("ui_showing", { n: shown.length, m: list.items.length }) : undefined}
        actions={active > 0 ? <Button size="sm" variant="ghost" onClick={() => setF(NO_AUDIT_FILTERS)}>{t("ui_clear")} ({active})</Button> : undefined}>
        <FilterSelect label={t("ad_fCategory")} allLabel={t("ui_all")} value={f.category} onChange={set("category")} options={opt(opts.categories)} />
        <FilterSelect label={t("ad_fAction")} allLabel={t("ui_all")} value={f.action} onChange={set("action")} options={opt(opts.actions)} />
        <FilterSelect label={t("ad_fActor")} allLabel={t("ui_all")} value={f.actor} onChange={set("actor")} options={opt(opts.actors, (x) => (x === "system" ? t("ad_systemActor") : `#${x}`))} />
        <FilterSelect label={t("ad_fResource")} allLabel={t("ui_all")} value={f.resource} onChange={set("resource")} options={opt(opts.resources)} />
        <FilterSearch label={t("ad_search")} value={f.query} onChange={set("query")} placeholder={t("ui_searchPh")} />
      </FilterBar>

      <ProblemAlert error={list.error} onRetry={() => void list.reload()} />
      {!list.loaded && list.loading ? <LoadingState label={t("loading")} />
        : list.loaded && list.items.length === 0 ? <EmptyState icon="audit" title={t("ad_empty")} />
        : list.loaded && shown.length === 0 ? <EmptyState icon="filter" title={t("ad_emptyFiltered")} action={<Button size="sm" onClick={() => setF(NO_AUDIT_FILTERS)}>{t("ui_clear")}</Button>} />
        : days.map((g) => (
          <TimelineGroup key={g.key} id={`ad-day-${g.key}`} title={dayLabel(t, lang, g.key, now)} count={t("ad_events", { n: g.items.length })}>
            {g.items.map((e) => (
              <TimelineItem key={e.id} tone={auditTone(e.action)} time={clockTime(e.occurred_at)} selected={openId === e.id}
                onSelect={() => { setOpenId(e.id); setTab("summary"); }} label={`${e.action} #${e.seq}`}>
                <span className="ad-act">{e.action}</span>
                <span className="ad-meta">
                  <span>{e.actor_user_id === null ? t("ui_noUser") : <>{t("ui_user")} <UserRef id={e.actor_user_id} /></>}</span>
                  {e.target_type && <span><Ltr mono>{e.target_type}{e.target_id && ` / ${e.target_id}`}</Ltr></span>}
                </span>
                <span className="ad-seq" dir="ltr">#{e.seq}</span>
              </TimelineItem>
            ))}
          </TimelineGroup>))}
      {list.items.length > 0 && <ListFooter shown={shown.length} total={list.items.length} next={list.next} loading={list.loading} onMore={list.loadMore} note={active > 0 ? t("ui_moreOnServer") : undefined} />}

      {selected && (
        <Drawer open onClose={() => setOpenId(null)} size="lg" title={t("ad_eventTitle", { seq: selected.seq })} closeLabel={t("ui_closePanel")}
          subtitle={<><Badge tone={auditTone(selected.action) === "neutral" ? "neutral" : auditTone(selected.action)}>{categoryOf(selected.action)}</Badge><Ltr mono>{selected.action}</Ltr></>}>
          <Tabs idBase={tabsId} dir={dir} label={t("ui_tabsLabel")} value={tab} onChange={setTab}
            tabs={[{ id: "summary", label: t("ad_tabSummary") }, { id: "payload", label: t("ad_tabPayload") }, { id: "chain", label: t("ad_tabChain") }]} />
          <TabPanel idBase={tabsId} id="summary" active={tab === "summary"}>
            <dl className="au-kv">
              <Row label={t("seq")}><Ltr mono>{selected.seq}</Ltr></Row>
              <Row label={t("ad_when")}><Ltr mono>{stamp(selected.occurred_at)}</Ltr> <span className="au-note">({t("ui_localTime")})</span></Row>
              <Row label={t("action")}><Ltr mono>{selected.action}</Ltr></Row>
              <Row label={t("actor")}>{selected.actor_user_id === null ? t("ad_systemActor") : <UserRef id={selected.actor_user_id} />}</Row>
              <Row label={t("ad_resource")}>{selected.target_type ? <Ltr mono>{selected.target_type}{selected.target_id && ` / ${selected.target_id}`}</Ltr> : "—"}</Row>
              <Row label={t("correlationId")}>{selected.correlation_id ? <Ltr mono>{selected.correlation_id}</Ltr> : "—"}</Row>
            </dl>
          </TabPanel>
          <TabPanel idBase={tabsId} id="payload" active={tab === "payload"}>
            {Object.keys(selected.details ?? {}).length === 0 ? <p className="au-note">{t("ad_noDetails")}</p> : <pre className="au-pre" dir="ltr">{JSON.stringify(selected.details, null, 2)}</pre>}
            <p className="au-note">{t("ui_copyNote")}</p>
          </TabPanel>
          <TabPanel idBase={tabsId} id="chain" active={tab === "chain"}>
            <dl className="au-kv">
              <Row label={t("ad_occurredIso")}><Ltr mono>{selected.occurred_at}</Ltr></Row>
              <Row label={t("ad_eventHash")}><Ltr mono>{selected.event_hash}</Ltr></Row>
              <Row label={t("ad_prevHash")}><Ltr mono>{selected.prev_hash}</Ltr></Row>
            </dl>
            <p className="au-note">{t("ad_chainNote")}</p>
          </TabPanel>
        </Drawer>
      )}
    </>
  );
}

export default function AuditPage() {
  return <RequirePermission permission="audit.read"><AuditView /></RequirePermission>;
}
