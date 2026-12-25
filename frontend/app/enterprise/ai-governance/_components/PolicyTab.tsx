"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { Button } from "../../../_design-system/components/Button";
import { Icon } from "../../../_design-system/components/Icon";
import { Input } from "../../../_design-system/components/Field";
import { SkeletonGroup } from "../../../_design-system/components/Skeleton";
import { UnavailableState } from "../../../_design-system/components/States";
import { useToast } from "../../../_design-system/components/Toast";
import {
  EMPTY_DRAFT, LICENSE_HINT_MAX, MAX_QUERY_MAX, MAX_QUERY_MIN, POLICY_CATEGORIES, SOURCE_KINDS, buildPolicyPut, unwrapPolicyResponse, classifyGovProblem, draftFromPolicy, errorsFor,
  fieldErrorMap, isDirty, policyErrorKey, toggleIn, validatePolicy,
} from "../../_lib/ai-governance-logic";
import type { PolicyDraft } from "../../_lib/ai-governance-logic";
import { orgPath } from "../../_lib/api-client";
import { UserRef } from "../../_lib/centre-ui";
import { useSession } from "../../_lib/session";
import { localDateTime } from "../../_governance/format";
import { localeOf } from "../../_lib/i18n";
import { focusFirstInvalid } from "../../_governance/parts";
import { ProblemAlert } from "../../_lib/ui";
import { useAction } from "../../_lib/use-action";
import { useAsync } from "../../_lib/use-async";
import { ServerErrors } from "./common";

export function PolicyTab({ providerIds, platformEgress, canManage, onSaved }: { providerIds: string[]; platformEgress: boolean | undefined; canManage: boolean; onSaved?: () => void }) {
  const { t, lang, client, orgId, me } = useSession();
  const formRef = useRef<HTMLFormElement>(null);
  const toast = useToast();
  const act = useAction();
  const load = useCallback(async () => unwrapPolicyResponse(await client.get<unknown>(orgPath(orgId as number, "/ai-egress-policy"))), [client, orgId]);
  const policy = useAsync(load, orgId !== null);
  const [draft, setDraft] = useState<PolicyDraft>(EMPTY_DRAFT);
  const [touched, setTouched] = useState(false);
  useEffect(() => { if (policy.data) { setDraft(draftFromPolicy(policy.data)); setTouched(false); } }, [policy.data]);

  const set = (patch: Partial<PolicyDraft>) => setDraft((d) => ({ ...d, ...patch }));
  const errs = validatePolicy(draft);
  const dirty = isDirty(draft, policy.data);
  const serverMap = fieldErrorMap(act.error?.status === 422 || act.error?.status === 400 ? act.error : null);
  const problem = policy.error ? classifyGovProblem(policy.error.status, policy.error.code) : null;
  const known = [...new Set([...providerIds, ...draft.providers])];
  const sourceErr = (code: Parameters<typeof errorsFor>[1], i: number) => errorsFor(errs, code, i).map((e) => t(policyErrorKey(code), { v: e.value ?? "" })).join(" ");

  async function save(e: React.FormEvent) {
    e.preventDefault();
    setTouched(true);
    if (errs.length > 0) { focusFirstInvalid(formRef.current); return; }
    if (orgId === null || !canManage) return;
    let ok = false;
    await act.run(async () => { await client.put<unknown>(orgPath(orgId, "/ai-egress-policy"), { body: buildPolicyPut(draft, policy.data) }); ok = true; });
    if (!ok) return;
    toast.push("success", t("AIG_pol_saved"));
    await policy.reload();
    onSaved?.();
  }

  if (problem === "unavailable") return <UnavailableState title={t("AIG_unavailableTitle")}>{t("AIG_unavailableBody")}</UnavailableState>;
  if (!policy.data && policy.status === "loading") return <SkeletonGroup label={t("loading")} lines={6} />;
  if (!policy.data) return <ProblemAlert error={policy.error} onRetry={() => void policy.reload()} />;
  const p = policy.data;
  const fresh = !p.version;
  const dis = !canManage || act.busy;

  return (
    <form ref={formRef} className="aig-form" onSubmit={(e) => void save(e)} noValidate aria-label={t("AIG_pol_title")}>
      <p className="aig-warn" role="note"><Icon name="alert" size={18} />{t("AIG_pol_warning")}</p>
      {platformEgress === false && <p className="aig-warn" role="status"><Icon name="lock" size={18} />{t("AIG_pol_masterOff")}</p>}
      <div className="aig-meta">
        {fresh ? <span>{t("AIG_pol_default")}</span> : <>
          <span>{t("AIG_pol_version")}: <bdi dir="ltr">v{p.version}</bdi></span>
          {p.updated_by != null && <span>{t("AIG_pol_updatedBy")}: <UserRef id={p.updated_by} meId={me?.id ?? null} /></span>}
          {p.updated_at && <span>{t("AIG_pol_updatedAt")}: <bdi>{localDateTime(localeOf(lang), p.updated_at)}</bdi></span>}
        </>}
        {dirty && <span className="au-badge au-badge--warning">{t("AIG_pol_unsaved")}</span>}
      </div>

      <label className="aig-check aig-check--switch">
        <input type="checkbox" role="switch" checked={draft.enabled} disabled={dis} onChange={(e) => set({ enabled: e.target.checked })} />
        {t("AIG_pol_enabled")}
      </label>
      <span className="au-field-hint">{t("AIG_pol_enabledHint")}</span>

      <fieldset className="aig-group">
        <legend>{t("AIG_pol_categories")}</legend>
        <div className="aig-checks">{POLICY_CATEGORIES.map((c) => (
          <label key={c} className="aig-check"><input type="checkbox" checked={draft.categories.includes(c)} disabled={dis} onChange={(e) => set({ categories: toggleIn(draft.categories, c, e.target.checked) })} />{t(`AIG_cat_${c}`)}</label>))}</div>
        <span className="au-field-hint">{t("AIG_pol_categoriesHint")}</span>
        <ServerErrors map={serverMap} field="allowed_categories" />
      </fieldset>

      <div className="aig-grid">
        <Input label={t("AIG_pol_maxQuery")} hint={t("AIG_pol_maxQueryHint")} type="number" inputMode="numeric" min={MAX_QUERY_MIN} max={MAX_QUERY_MAX} dir="ltr"
          value={draft.maxQueryChars} disabled={dis} onChange={(e) => set({ maxQueryChars: e.target.value })}
          error={touched && errorsFor(errs, "maxQuery").length ? t("AIG_perr_maxQuery") : serverMap.max_query_chars?.join(" \u00b7 ")} />
        <fieldset className="aig-group">
          <legend>{t("AIG_pol_providers")}</legend>
          {known.length === 0 ? <span className="au-note">{t("AIG_pol_noProviders")}</span>
            : <div className="aig-checks">{known.map((id) => (
              <label key={id} className="aig-check"><input type="checkbox" checked={draft.providers.includes(id)} disabled={dis} onChange={(e) => set({ providers: toggleIn(draft.providers, id, e.target.checked) })} /><bdi dir="ltr">{id}</bdi></label>))}</div>}
          <span className="au-field-hint">{t("AIG_pol_providersHint")}</span>
          <ServerErrors map={serverMap} field="allowed_providers" />
        </fieldset>
      </div>

      <div className="aig-grid">
        <div className="au-field">
          <label htmlFor="aig-hosts">{t("AIG_pol_urlHosts")}</label>
          <textarea id="aig-hosts" className="au-textarea aig-ta" dir="ltr" value={draft.urlHosts} disabled={dis} spellCheck={false} onChange={(e) => set({ urlHosts: e.target.value })}
            aria-describedby="aig-hosts-h" aria-invalid={touched && errorsFor(errs, "urlHost").length ? true : undefined} />
          <span id="aig-hosts-h" className="au-field-hint">{t("AIG_pol_urlHostsHint")}</span>
          {touched && errorsFor(errs, "urlHost").map((e, i) => <span key={i} className="au-field-error" role="alert">{t("AIG_perr_urlHost", { v: e.value ?? "" })}</span>)}
          <ServerErrors map={serverMap} field="allowed_url_hosts" />
        </div>
        <div className="au-field">
          <label htmlFor="aig-terms">{t("AIG_pol_terms")}</label>
          <textarea id="aig-terms" className="au-textarea aig-ta" value={draft.privateTerms} disabled={dis} spellCheck={false} onChange={(e) => set({ privateTerms: e.target.value })} aria-describedby="aig-terms-h" />
          <span id="aig-terms-h" className="au-field-hint">{t("AIG_pol_termsHint")}</span>
          <ServerErrors map={serverMap} field="private_terms" />
        </div>
      </div>

      <label className="aig-check aig-check--switch">
        <input type="checkbox" role="switch" checked={draft.retrievalEnabled} disabled={dis} onChange={(e) => set({ retrievalEnabled: e.target.checked })} />
        {t("AIG_pol_retrieval")}
      </label>
      <span className="au-field-hint">{t("AIG_pol_retrievalHint")}</span>
      {touched && errorsFor(errs, "retrievalNoSources").length > 0 && <span className="au-field-error" role="alert">{t("AIG_perr_retrievalNoSources")}</span>}

      <section aria-label={t("AIG_pol_sources")} className="aig-group">
        <div className="au-sectionhead"><h2>{t("AIG_pol_sources")}</h2>
          <Button size="sm" icon={<Icon name="plus" size={14} />} disabled={dis} onClick={() => set({ sources: [...draft.sources, { kind: "docs", host: "", prefixes: "", ports: "", licenseHint: "" }] })}>{t("AIG_pol_addSource")}</Button></div>
        {draft.sources.length === 0 && <p className="au-note">{t("AIG_pol_noSources")}</p>}
        {draft.sources.map((s, i) => {
          const upd = (patch: Partial<typeof s>) => set({ sources: draft.sources.map((x, j) => (j === i ? { ...x, ...patch } : x)) });
          const hostErr = touched ? [sourceErr("sourceHost", i), sourceErr("sourceDuplicate", i)].filter(Boolean).join(" ") : "";
          return (
            <fieldset key={i} className="aig-src">
              <legend className="au-sr-only">{t("AIG_pol_sources")} {i + 1}</legend>
              <div className="au-field">
                <label htmlFor={`aig-sk-${i}`}>{t("AIG_pol_srcKind")}</label>
                <select id={`aig-sk-${i}`} className="au-select au-select--field" value={s.kind} disabled={dis} onChange={(e) => upd({ kind: e.target.value })}>
                  {SOURCE_KINDS.map((k) => <option key={k} value={k}>{t(`AIG_src_${k}`)}</option>)}</select>
              </div>
              <Input label={t("AIG_pol_srcHost")} dir="ltr" value={s.host} disabled={dis} spellCheck={false} placeholder="docs.example.org" onChange={(e) => upd({ host: e.target.value })} error={hostErr || undefined} />
              <div className="au-field">
                <label htmlFor={`aig-sp-${i}`}>{t("AIG_pol_srcPrefixes")}</label>
                <textarea id={`aig-sp-${i}`} className="au-textarea aig-ta aig-ta--short" value={s.prefixes} disabled={dis} spellCheck={false} onChange={(e) => upd({ prefixes: e.target.value })}
                  aria-describedby={`aig-sp-${i}-h${touched && sourceErr("sourcePrefix", i) ? ` aig-sp-${i}-e` : ""}`} aria-invalid={touched && sourceErr("sourcePrefix", i) ? true : undefined} />
                <span id={`aig-sp-${i}-h`} className="au-field-hint">{t("AIG_pol_srcPrefixesHint")}</span>
                {touched && sourceErr("sourcePrefix", i) && <span id={`aig-sp-${i}-e`} className="au-field-error" role="alert">{sourceErr("sourcePrefix", i)}</span>}
              </div>
              <Input label={t("GV_src_ports")} hint={t("GV_src_portsHint")} dir="ltr" inputMode="numeric" value={s.ports ?? ""} disabled={dis} spellCheck={false}
                onChange={(e) => upd({ ports: e.target.value })} error={(touched && [sourceErr("sourcePort", i), sourceErr("sourcePortCount", i)].filter(Boolean).join(" ")) || undefined} />
              <Input label={t("GV_src_license")} hint={t("GV_src_licenseHint")} dir="ltr" value={s.licenseHint ?? ""} maxLength={LICENSE_HINT_MAX} disabled={dis} spellCheck={false}
                onChange={(e) => upd({ licenseHint: e.target.value })} error={(touched && sourceErr("sourceLicense", i)) || undefined} />
              <Button size="sm" variant="ghost" disabled={dis} onClick={() => set({ sources: draft.sources.filter((_, j) => j !== i) })} icon={<Icon name="close" size={14} />}>{t("AIG_pol_removeSource")}</Button>
            </fieldset>
          );
        })}
        <ServerErrors map={serverMap} field="retrieval_sources" />
      </section>

      {touched && errs.length > 0 && <div className="ent-alert ent-alert-error" role="alert" tabIndex={-1} data-error-summary><strong>{t("AIG_pol_clientErrors")}</strong>
        <ul className="aig-errs">{errs.map((e, i) => <li key={i}>{t(policyErrorKey(e.code), { v: e.value ?? "" })}</li>)}</ul></div>}
      {act.error && <p className="au-note" role="note">{t("AIG_pol_serverErrors")}</p>}
      <ProblemAlert error={act.error} />
      {!canManage && <p className="aig-readonly">{t("AIG_readOnly")}</p>}
      <div className="aig-actions">
        <Button variant="primary" type="submit" loading={act.busy} disabled={!canManage || !dirty} title={canManage ? undefined : t("AIG_needManage")}>{act.busy ? t("AIG_pol_saving") : t("AIG_pol_save")}</Button>
        <Button onClick={() => { setDraft(draftFromPolicy(policy.data)); setTouched(false); act.clear(); }} disabled={!dirty || act.busy}>{t("AIG_pol_reset")}</Button>
      </div>
    </form>
  );
}
