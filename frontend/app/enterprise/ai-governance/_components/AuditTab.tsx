"use client";
import { useCallback, useState } from "react";
import { Button } from "../../../_design-system/components/Button";
import { Drawer } from "../../../_design-system/components/Drawer";
import { FilterBar, FilterSelect } from "../../../_design-system/components/FilterBar";
import { Icon } from "../../../_design-system/components/Icon";
import { SkeletonGroup } from "../../../_design-system/components/Skeleton";
import { EmptyState, UnavailableState } from "../../../_design-system/components/States";
import {
  AUDIT_DECISIONS, AUDIT_KINDS, NO_AUDIT_FILTERS, auditQuery, auditTarget, classifyGovProblem, decisionLabelKey, decisionTone, kindLabelKey, licenseSummary, shortHash,
} from "../../_lib/ai-governance-logic";
import type { AuditFilters, EgressAuditRecord } from "../../_lib/ai-governance-logic";
import { orgPath } from "../../_lib/api-client";
import { ListFooter, Ltr, UserRef } from "../../_lib/centre-ui";
import { useSession } from "../../_lib/session";
import { localDateTime } from "../../_governance/format";
import { localeOf } from "../../_lib/i18n";
import type { Page } from "../../_lib/types";
import { ProblemAlert } from "../../_lib/ui";
import { usePagedList } from "../../_lib/use-paged-list";
import { CodeChips, Kv, ToneBadge } from "./common";

const orDash = (v: unknown) => (v === null || v === undefined || v === "" ? "\u2014" : String(v));

export function AuditTab() {
  const { t, lang, client, orgId, me } = useSession();
  const [f, setF] = useState<AuditFilters>(NO_AUDIT_FILTERS);
  const [open, setOpen] = useState<EgressAuditRecord | null>(null);
  const fetchPage = useCallback((cursor: string | null) => client.get<Page<EgressAuditRecord>>(orgPath(orgId as number, "/ai-egress-audit"), { query: auditQuery(f, cursor) }), [client, orgId, f]);
  const list = usePagedList<EgressAuditRecord>(fetchPage, orgId !== null);
  const problem = list.error ? classifyGovProblem(list.error.status, list.error.code) : null;
  const filtered = f.kind !== "" || f.decision !== "";

  return (
    <div className="aig-page">
      <p className="au-note">{t("AIG_aud_note")}</p>
      <FilterBar label={t("ui_filters")} actions={<Button size="sm" onClick={() => void list.reload()} loading={list.loading && list.loaded} icon={<Icon name="refresh" size={14} />}>{t("refresh")}</Button>}>
        <FilterSelect label={t("AIG_aud_filterKind")} value={f.kind} onChange={(v) => setF({ ...f, kind: v })} allLabel={t("AIG_aud_all")} options={AUDIT_KINDS.map((k) => ({ value: k, label: t(kindLabelKey(k)) }))} />
        <FilterSelect label={t("AIG_aud_filterDecision")} value={f.decision} onChange={(v) => setF({ ...f, decision: v })} allLabel={t("AIG_aud_all")} options={AUDIT_DECISIONS.map((k) => ({ value: k, label: t(decisionLabelKey(k)) }))} />
      </FilterBar>

      {problem === "unavailable" ? <UnavailableState title={t("AIG_unavailableTitle")}>{t("AIG_unavailableBody")}</UnavailableState>
        : <ProblemAlert error={list.error} onRetry={() => void list.reload()} />}
      {!list.loaded && list.loading ? <SkeletonGroup label={t("loading")} lines={5} />
        : list.loaded && list.items.length === 0 ? <EmptyState icon="audit" title={filtered ? t("AIG_aud_emptyFiltered") : t("AIG_aud_empty")} action={filtered ? <Button size="sm" onClick={() => setF(NO_AUDIT_FILTERS)}>{t("ui_clear")}</Button> : undefined} />
        : list.loaded && (
          <div className="au-table-wrap" role="region" aria-label={t("AIG_aud_title")} tabIndex={0}>
            <table className="au-table au-table--stack">
              <caption className="au-sr-only">{t("AIG_aud_title")}</caption>
              <thead><tr><th scope="col">{t("AIG_colTime")}</th><th scope="col">{t("AIG_colKind")}</th><th scope="col">{t("AIG_colDecision")}</th><th scope="col">{t("AIG_colCategory")}</th><th scope="col">{t("AIG_colQuery")}</th><th scope="col">{t("AIG_colTarget")}</th><th scope="col">{t("AIG_colReasons")}</th><th scope="col">{t("AIG_colHash")}</th><th scope="col">{t("actions")}</th></tr></thead>
              <tbody>{list.items.map((r) => {
                const tgt = auditTarget(r);
                const hash = r.content_sha256 || r.query_sha256;
                return (
                  <tr key={String(r.id)}>
                    <td><span className="au-cell-label">{t("AIG_colTime")}</span>{r.created_at ? <bdi>{localDateTime(localeOf(lang), r.created_at)}</bdi> : "\u2014"}</td>
                    <td><span className="au-cell-label">{t("AIG_colKind")}</span>{t(kindLabelKey(r.kind))}</td>
                    <td><span className="au-cell-label">{t("AIG_colDecision")}</span><ToneBadge tone={decisionTone(r.decision)}>{t(decisionLabelKey(r.decision))}</ToneBadge></td>
                    <td><span className="au-cell-label">{t("AIG_colCategory")}</span>{r.category ? <Ltr>{r.category}</Ltr> : "\u2014"}</td>
                    <td><span className="au-cell-label">{t("AIG_colQuery")}</span><span className="aig-q">{r.normalized_query || r.url || "\u2014"}</span></td>
                    <td><span className="au-cell-label">{t("AIG_colTarget")}</span>{tgt ? <Ltr mono>{tgt}</Ltr> : "\u2014"}</td>
                    <td><span className="au-cell-label">{t("AIG_colReasons")}</span><CodeChips codes={[...(r.reasons ?? []), ...(r.detections ?? []).filter((d) => !(r.reasons ?? []).includes(d))]} /></td>
                    <td><span className="au-cell-label">{t("AIG_colHash")}</span>{hash ? <Ltr mono>{shortHash(hash)}</Ltr> : "\u2014"}</td>
                    <td><span className="au-cell-label">{t("actions")}</span><Button size="sm" onClick={() => setOpen(r)}>{t("AIG_aud_open")}<span className="au-sr-only"> {String(r.id)}</span></Button></td>
                  </tr>);
              })}</tbody>
            </table>
          </div>
        )}
      {list.items.length > 0 && <ListFooter shown={list.items.length} total={list.items.length} next={list.next} loading={list.loading} onMore={list.loadMore} />}

      <Drawer open={open !== null} onClose={() => setOpen(null)} title={t("AIG_aud_drawer")} subtitle={open ? <Ltr mono>{String(open.id)}</Ltr> : undefined} closeLabel={t("ui_closePanel")} size="lg">
        {open && (
          <div className="aig-result">
            <div className="aig-caps"><ToneBadge tone={decisionTone(open.decision)}>{t(decisionLabelKey(open.decision))}</ToneBadge><span className="au-chip-static">{t(kindLabelKey(open.kind))}</span></div>
            <Kv rows={[
              { label: t("AIG_colTime"), value: open.created_at ? <bdi>{localDateTime(localeOf(lang), open.created_at)}</bdi> : "\u2014" },
              { label: t("AIG_colCategory"), value: open.category ? <Ltr>{open.category}</Ltr> : "\u2014" },
              { label: t("AIG_colQuery"), value: open.normalized_query ? <span className="aig-q" style={{ maxWidth: "none" }}>{open.normalized_query}</span> : "\u2014" },
              { label: t("AIG_f_queryChars"), value: orDash(open.query_chars) },
              { label: t("AIG_colTarget"), value: auditTarget(open) ? <Ltr mono>{auditTarget(open)}</Ltr> : "\u2014" },
              { label: t("AIG_f_url"), value: open.url ? <Ltr mono>{open.url}</Ltr> : "\u2014" },
              { label: t("AIG_f_finalUrl"), value: open.final_url ? <Ltr mono>{open.final_url}</Ltr> : "\u2014" },
              { label: t("AIG_f_ip"), value: open.resolved_ip ? <Ltr mono>{open.resolved_ip}</Ltr> : "\u2014" },
              { label: t("AIG_f_queryHash"), value: open.query_sha256 ? <Ltr mono>{open.query_sha256}</Ltr> : "\u2014" },
              { label: t("AIG_f_contentHash"), value: open.content_sha256 ? <Ltr mono>{open.content_sha256}</Ltr> : "\u2014" },
              { label: t("AIG_f_license"), value: licenseSummary(open.license) ? <Ltr>{licenseSummary(open.license)}</Ltr> : "\u2014" },
              { label: t("AIG_f_policyVersion"), value: open.policy_version != null ? <Ltr mono>v{open.policy_version}</Ltr> : "\u2014" },
              { label: t("AIG_f_actor"), value: <UserRef id={open.actor_user_id ?? null} meId={me?.id ?? null} /> },
              { label: t("AIG_f_requestId"), value: open.request_id ? <Ltr mono>{open.request_id}</Ltr> : "\u2014" },
              { label: t("AIG_f_reasons"), value: <CodeChips codes={open.reasons} /> },
              { label: t("AIG_f_detections"), value: <CodeChips codes={open.detections} /> },
            ]} />
          </div>
        )}
      </Drawer>
    </div>
  );
}
