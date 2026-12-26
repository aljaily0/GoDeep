"use client";
import { useState } from "react";
import { Button } from "../../../_design-system/components/Button";
import { ConfirmDialog } from "../../../_design-system/components/ConfirmDialog";
import { Icon } from "../../../_design-system/components/Icon";
import { SkeletonGroup } from "../../../_design-system/components/Skeleton";
import { EmptyState } from "../../../_design-system/components/States";
import { useToast } from "../../../_design-system/components/Toast";
import {
  approvalKind, approvalLabelKey, approvalTone, formatPricing, formatTokens, healthLabelKey, healthTone, locationLabelKey, locationTone,
  globallyDisabled, modelActionBody, modelActions, normalizeHealthState, providerLocation, providerSwitchBody, retryInSeconds, tenantToggle, validReason,
} from "../../_lib/ai-governance-logic";
import type { AiModel, AiProvider, ProvidersResponse } from "../../_lib/ai-governance-logic";
import { orgPath } from "../../_lib/api-client";
import { Ltr } from "../../_lib/centre-ui";
import { useSession } from "../../_lib/session";
import { localDateTime } from "../../_governance/format";
import { localeOf } from "../../_lib/i18n";
import { ProblemAlert } from "../../_lib/ui";
import { useAction } from "../../_lib/use-action";
import { useNow } from "../../_lib/use-now";
import { ToneBadge } from "./common";

type Pending = { kind: "approve" | "disable"; provider: string; model: string } | { kind: "p-disable" | "p-enable"; provider: string } | null;

export function PlatformSwitch({ on }: { on: boolean | undefined }) {
  const { t } = useSession();
  const cls = on === true ? "aig-platform aig-platform--on" : on === false ? "aig-platform aig-platform--off" : "aig-platform";
  return (
    <section className={cls} aria-label={t("AIG_platformSwitch")}>
      <Icon name={on ? "globe" : "lock"} size={28} />
      <div className="aig-platform-body">
        <strong>{t("AIG_platformSwitch")}</strong>
        <p>{on === true ? t("AIG_platformOn") : on === false ? t("AIG_platformOff") : t("AIG_platformUnknown")}</p>
        <small>{t("AIG_serverSetting")}</small>
      </div>
      {on !== undefined && <span className="aig-platform-state"><ToneBadge tone={on ? "warning" : "success"}>{on ? t("AIG_egressOn") : t("AIG_egressOff")}</ToneBadge></span>}
    </section>
  );
}

function ModelRow({ p, m, canManage, onAct }: { p: AiProvider; m: AiModel; canManage: boolean; onAct: (k: "approve" | "disable") => void }) {
  const { t, lang } = useSession();
  const k = approvalKind(m);
  const price = formatPricing(m.pricing);
  const actions = modelActions(k);
  const caps = m.capabilities ?? [];
  return (
    <tr>
      <td><Ltr mono>{m.model_id}</Ltr>{m.model_version ? <> <Ltr mono>{m.model_version}</Ltr></> : null}
        <div className="aig-caps">{m.location && <ToneBadge tone={m.location === "local" ? "success" : "warning"}>{t(`AIG_loc_${m.location === "local" ? "local" : "external"}`)}</ToneBadge>}
          {m.quality_tier && <span className="au-chip-static">{t("AIG_tier")}: {m.quality_tier}</span>}</div></td>
      <td><span className="au-cell-label">{t("AIG_colCaps")}</span>{caps.length === 0 ? "\u2014" : <span className="aig-caps">{caps.map((c) => <span key={c} className="au-chip-static"><Ltr>{c}</Ltr></span>)}</span>}</td>
      <td><span className="au-cell-label">{t("AIG_colCtx")}</span><Ltr mono>{formatTokens(m.context_window)}</Ltr></td>
      <td><span className="au-cell-label">{t("AIG_colMaxOut")}</span><Ltr mono>{formatTokens(m.max_output_tokens)}</Ltr></td>
      <td><span className="au-cell-label">{t("AIG_colPricing")}</span>
        {price ? <span className="aig-price"><Ltr>{t("AIG_pricing", { i: price.input, o: price.output, c: price.currency })}</Ltr>{price.cached && <small><Ltr>{t("AIG_cachedPrice", { v: price.cached })}</Ltr></small>}</span> : <span className="au-note">{t("AIG_noPricing")}</span>}</td>
      <td><span className="au-cell-label">{t("AIG_colApproval")}</span><ToneBadge tone={approvalTone(k)}>{t(approvalLabelKey(k))}</ToneBadge>
        {m.approval?.decided_at && <div className="au-note"><bdi>{localDateTime(localeOf(lang), m.approval.decided_at)}</bdi>{m.approval.decided_by != null && <> {t("AIG_decidedBy", { u: m.approval.decided_by })}</>}</div>}</td>
      <td><span className="au-cell-label">{t("actions")}</span>
        <span className="aig-caps">{actions.map((a) => (
          <Button key={a} size="sm" variant={a === "disable" ? "secondary" : "primary"} disabled={!canManage} title={canManage ? undefined : t("AIG_needManage")} onClick={() => onAct(a)}>
            {t(a === "approve" ? "AIG_approve" : "AIG_disable")}<span className="au-sr-only"> {p.provider_id} {m.model_id}</span></Button>))}</span></td>
    </tr>
  );
}

export function ProvidersTab({ data, loading, error, reload, canManage }: {
  data: ProvidersResponse | null; loading: boolean; error: Error | null; reload: () => void; canManage: boolean;
}) {
  const { t, lang, client, orgId } = useSession();
  const toast = useToast();
  const act = useAction();
  const now = useNow(1000);
  const [pending, setPending] = useState<Pending>(null);
  const [note, setNote] = useState("");

  function close() { if (!act.busy) { setPending(null); setNote(""); act.clear(); } }
  const title = !pending ? "" : pending.kind === "approve" ? t("AIG_approveTitle", { m: pending.model })
    : pending.kind === "disable" ? t("AIG_disableTitle", { m: pending.model })
    : pending.kind === "p-disable" ? t("AIG_provDisableTitle", { p: pending.provider }) : t("AIG_provEnableTitle", { p: pending.provider });
  const body = !pending ? "" : pending.kind === "approve" ? t("AIG_approveBody") : pending.kind === "disable" ? t("AIG_disableBody")
    : pending.kind === "p-disable" ? t("AIG_provDisableBody") : t("AIG_provEnableBody");
  const isModel = pending?.kind === "approve" || pending?.kind === "disable";
  const reasonMissing = !!pending && !isModel && !validReason(note);

  async function run() {
    if (!pending || orgId === null || reasonMissing) return;
    const p = pending;
    let ok = false;
    await act.run(async () => {
      if (p.kind === "approve" || p.kind === "disable") {
        await client.post<unknown>(orgPath(orgId, p.kind === "approve" ? "/ai-models/approve" : "/ai-models/disable"), { body: modelActionBody(p.provider, p.model, note) });
      } else {
        await client.post<unknown>(orgPath(orgId, `/ai-providers/${encodeURIComponent(p.provider)}/${p.kind === "p-disable" ? "disable" : "enable"}`), { body: providerSwitchBody(note) });
      }
      ok = true;
    });
    if (!ok) return;
    toast.push("success", t(p.kind === "approve" ? "AIG_modelApproved" : p.kind === "disable" ? "AIG_modelDisabled" : p.kind === "p-disable" ? "AIG_provDisabled" : "AIG_provEnabled"));
    setPending(null); setNote(""); act.clear();
    reload();
  }

  return (
    <div className="aig-page">
      <PlatformSwitch on={data?.external_egress_enabled} />
      <ProblemAlert error={error} onRetry={reload} />
      {!data && loading ? <SkeletonGroup label={t("loading")} lines={5} />
        : data && data.providers.length === 0 ? <EmptyState icon="server" title={t("AIG_noProviders")} />
        : data && (
          <div className="aig-providers">
            {data.providers.map((p) => {
              const state = normalizeHealthState(p.health?.state);
              const loc = providerLocation(p);
              const retry = retryInSeconds(p.health?.retry_at, now.getTime());
              const toggle = tenantToggle(p);
              const gOff = globallyDisabled(p);
              const tOff = normalizeHealthState(p.tenant?.state) === "DISABLED";
              return (
                <article key={p.provider_id} className="aig-card" aria-label={p.provider_id}>
                  <div className="aig-card-head">
                    <div className="aig-card-title">
                      <Icon name="server" size={20} /><h2><Ltr mono>{p.provider_id}</Ltr></h2>
                      <ToneBadge tone={locationTone(loc)}>{t(locationLabelKey(loc))}</ToneBadge>
                      <ToneBadge tone={healthTone(state)}>{t(healthLabelKey(state))}</ToneBadge>
                    </div>
                    <Button size="sm" variant={toggle === "disable" ? "secondary" : "primary"} disabled={!canManage} title={canManage ? undefined : t("AIG_needManage")}
                      onClick={() => setPending({ kind: toggle === "disable" ? "p-disable" : "p-enable", provider: p.provider_id })}>
                      {t(toggle === "disable" ? "AIG_disableProvider" : "AIG_enableProvider")}</Button>
                  </div>
                  <dl className="aig-health">
                    <div><dt>{t("AIG_scopeGlobal")}:</dt><dd><ToneBadge tone={gOff ? "error" : "success"}>{gOff ? t("AIG_scopeDisabled") : t("AIG_scopeEnabled")}</ToneBadge></dd></div>
                    <div><dt>{t("AIG_scopeTenant")}:</dt><dd><ToneBadge tone={tOff ? "error" : "success"}>{tOff ? t("AIG_scopeDisabled") : t("AIG_scopeEnabled")}</ToneBadge></dd></div>
                    {p.effective_state && <div><dt>{t("AIG_effective")}:</dt><dd><ToneBadge tone={p.effective_state === "disabled" ? "error" : "success"}>{p.effective_state === "disabled" ? t("AIG_scopeDisabled") : t("AIG_scopeEnabled")}</ToneBadge></dd></div>}
                  </dl>
                  {gOff && <p className="aig-detail" role="note">{t("AIG_globalDisabledNote")}</p>}
                  {p.health && (
                    <dl className="aig-health">
                      {p.health.consecutive_failures != null && <div><dt>{t("AIG_failures")}:</dt><dd><Ltr mono>{p.health.consecutive_failures}</Ltr></dd></div>}
                      {p.health.retry_at && <div><dt>{t("AIG_retryAt")}:</dt><dd><bdi>{localDateTime(localeOf(lang), p.health.retry_at)}</bdi>{retry !== null && <> ({retry > 0 ? t("AIG_retryIn", { n: retry }) : t("AIG_retryNow")})</>}</dd></div>}
                    </dl>
                  )}
                  {p.health?.detail && <p className="aig-detail">{p.health.detail}</p>}
                  {(p.models ?? []).length === 0 ? <p className="au-note">{t("AIG_noModels")}</p> : (
                    <div className="au-table-wrap" role="region" aria-label={p.provider_id} tabIndex={0}>
                      <table className="au-table au-table--stack">
                        <caption className="au-sr-only">{p.provider_id}</caption>
                        <thead><tr><th scope="col">{t("AIG_colModel")}</th><th scope="col">{t("AIG_colCaps")}</th><th scope="col">{t("AIG_colCtx")}</th><th scope="col">{t("AIG_colMaxOut")}</th><th scope="col">{t("AIG_colPricing")}</th><th scope="col">{t("AIG_colApproval")}</th><th scope="col">{t("actions")}</th></tr></thead>
                        <tbody>{(p.models ?? []).map((m) => (
                          <ModelRow key={m.model_id} p={p} m={m} canManage={canManage} onAct={(k) => setPending({ kind: k, provider: p.provider_id, model: m.model_id })} />))}</tbody>
                      </table>
                    </div>
                  )}
                </article>
              );
            })}
          </div>
        )}
      <ConfirmDialog open={pending !== null} title={title} onCancel={close} onConfirm={() => void run()} busy={act.busy}
        confirmLabel={pending ? t(pending.kind === "approve" ? "AIG_approve" : pending.kind === "p-enable" ? "AIG_enableProvider" : pending.kind === "p-disable" ? "AIG_disableProvider" : "AIG_disable") : ""}
        cancelLabel={t("cancel")} tone={pending?.kind === "disable" || pending?.kind === "p-disable" ? "danger" : "primary"}>
        <p>{body}</p>
        <div className="au-field">
          <label htmlFor="aig-note">{isModel ? t("AIG_note") : t("AIG_reason")}</label>
          <textarea id="aig-note" className="au-textarea aig-note-ta" value={note} maxLength={500} onChange={(e) => setNote(e.target.value)} aria-describedby="aig-note-h" aria-required={!isModel || undefined} aria-invalid={reasonMissing && note.length > 0 ? true : undefined} />
          <span id="aig-note-h" className="au-field-hint">{isModel ? t("AIG_noteHint") : t("AIG_reasonHint")}</span>
        </div>
        <ProblemAlert error={act.error} />
      </ConfirmDialog>
    </div>
  );
}
