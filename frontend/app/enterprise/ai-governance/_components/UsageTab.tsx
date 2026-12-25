"use client";
import { useCallback } from "react";
import { Button } from "../../../_design-system/components/Button";
import { Icon } from "../../../_design-system/components/Icon";
import { SkeletonGroup } from "../../../_design-system/components/Skeleton";
import { EmptyState, UnavailableState } from "../../../_design-system/components/States";
import { PostureStrip } from "../../_governance/parts";
import { parseUsage } from "../../_lib/ai-governance-logic";
import { orgPath } from "../../_lib/api-client";
import { Ltr } from "../../_lib/centre-ui";
import { formatNumber } from "../../_lib/i18n";
import { useSession } from "../../_lib/session";
import { ProblemAlert } from "../../_lib/ui";
import { useAsync } from "../../_lib/use-async";

/** Read-only view of GET /ai-usage (server aggregates, metadata only). */
export function UsageTab() {
  const { t, lang, client, orgId } = useSession();
  const load = useCallback(() => client.get<unknown>(orgPath(orgId as number, "/ai-usage")), [client, orgId]);
  const res = useAsync(load, orgId !== null);
  if (res.status === "error") return <ProblemAlert error={res.error} onRetry={() => void res.reload()} />;
  if (res.data === null) return <SkeletonGroup label={t("loading")} lines={4} />;
  const u = parseUsage(res.data);
  if (!u) return <UnavailableState title={t("GV_usage_unreadable")} />;
  const n = (v: number) => formatNumber(lang, v);
  const cost = (v: number) => <bdi dir="ltr">{v.toFixed(4)}</bdi>;
  const cols = [t("GV_usage_period"), t("GV_usage_model"), t("GV_usage_purpose"), t("GV_usage_requests"), t("GV_usage_succeeded"), t("GV_usage_denied"), t("GV_usage_failed"), t("GV_usage_tokens"), t("GV_usage_cost")];
  return (
    <div className="gv-page">
      <p className="au-note">{t("GV_usage_note")}</p>
      <div><Button size="sm" onClick={() => void res.reload()} loading={res.status === "loading"} icon={<Icon name="refresh" size={14} />}>{t("refresh")}</Button></div>
      {u.totals.length === 0 ? <EmptyState icon="inbox" title={t("GV_usage_empty")} /> : (
        <>
          <PostureStrip label={t("GV_tab_usage")} items={[
            { id: "req", label: t("GV_usage_requests"), icon: "server", value: n(u.requests) },
            { id: "den", label: t("GV_usage_denied"), icon: "lock", value: n(u.denied) },
            { id: "fail", label: t("GV_usage_failed"), icon: "alert", value: n(u.failed) },
            { id: "tok", label: t("GV_usage_tokens"), icon: "info", value: n(u.tokens) },
            { id: "cost", label: t("GV_usage_cost"), icon: "info", value: cost(u.cost) },
          ]} />
          <div className="au-table-wrap" role="region" aria-label={t("GV_usage_title")} tabIndex={0}>
            <table className="au-table au-table--stack">
              <caption className="au-sr-only">{t("GV_usage_title")}</caption>
              <thead><tr>{cols.map((c) => <th key={c} scope="col">{c}</th>)}</tr></thead>
              <tbody>{u.totals.map((r, i) => {
                const cells = [<Ltr key="p">{r.period}</Ltr>, <Ltr key="m" mono>{r.provider} / {r.model}</Ltr>, <Ltr key="u">{r.purpose}</Ltr>,
                  n(r.requests), n(r.succeeded), n(r.denied), n(r.failed), n(r.input_tokens + r.output_tokens), cost(r.cost_estimated)];
                return <tr key={i}>{cells.map((c, j) => <td key={j}><span className="au-cell-label">{cols[j]}</span>{c}</td>)}</tr>;
              })}</tbody>
            </table>
          </div>
        </>
      )}
    </div>
  );
}
