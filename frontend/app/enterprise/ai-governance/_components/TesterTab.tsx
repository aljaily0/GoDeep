"use client";
import { useRef, useState } from "react";
import { Button } from "../../../_design-system/components/Button";
import { Icon } from "../../../_design-system/components/Icon";
import { Input } from "../../../_design-system/components/Field";
import {
  ANSWER_MAX_QUERY, POLICY_CATEGORIES, RETRIEVE_PURPOSES, classifyGovProblem, codeBlockText, confirmBody, confirmSecondsLeft, confirmationUsable, decisionLabelKey, decisionTone,
  denialReasons, findingText, licenseDecisionTone, queryBody, resultHasWarnings, retrieveBody, validateQueryInput, validateRetrieveInput,
} from "../../_lib/ai-governance-logic";
import type { GovProblem, PreparedQuery, QueryDraft, QueryResult, RetrieveResult } from "../../_lib/ai-governance-logic";
import type { ApiProblemError } from "../../_lib/api-client";
import { orgPath } from "../../_lib/api-client";
import { Ltr } from "../../_lib/centre-ui";
import { useSession } from "../../_lib/session";
import { localDateTime } from "../../_governance/format";
import { localeOf } from "../../_lib/i18n";
import { focusFirstInvalid } from "../../_governance/parts";
import { ProblemAlert } from "../../_lib/ui";
import { useAction } from "../../_lib/use-action";
import { useNow } from "../../_lib/use-now";
import { CodeChips, Kv, ToneBadge } from "./common";

function Untrusted() {
  const { t } = useSession();
  return <div className="aig-untrusted" role="note"><Icon name="alert" size={18} /><strong>{t("AIG_tst_untrusted")}</strong><span>{t("AIG_tst_untrustedNote")}</span></div>;
}

/** A failed call is never rendered as a result: denial, unavailable, invalid and forbidden each get their own state. */
function Failure({ error }: { error: ApiProblemError }) {
  const { t } = useSession();
  const kind: GovProblem = classifyGovProblem(error.status, error.code);
  if (kind === "denied") {
    const reasons = denialReasons(error);
    return (
      <div className="ent-alert ent-alert-error" role="alert">
        <strong>{t("AIG_tst_deniedTitle")}</strong><p>{t("AIG_tst_deniedBody")}</p>
        <p className="ent-meta">{t("AIG_tst_reasons")}:</p>
        {reasons.length ? <CodeChips codes={reasons} /> : <span className="au-note">{t("AIG_tst_noReasons")}</span>}
        {error.code && <p className="ent-meta"><code>{error.code}</code></p>}
        {error.correlationId && <p className="ent-meta"><code>{error.correlationId}</code></p>}
      </div>
    );
  }
  if (kind === "unavailable") {
    return <div className="ent-alert ent-alert-info" role="status"><strong>{t("AIG_tst_unavailableTitle")}</strong><p>{t("AIG_tst_unavailableBody")}</p>
      {error.code && <p className="ent-meta"><code>{error.code}</code></p>}{error.correlationId && <p className="ent-meta"><code>{error.correlationId}</code></p>}</div>;
  }
  return <ProblemAlert error={error} />;
}

function QueryPanel() {
  const { t, client, orgId } = useSession();
  const formRef = useRef<HTMLFormElement>(null);
  const prepAct = useAction();
  const sendAct = useAction();
  const now = useNow(1000);
  const [category, setCategory] = useState("");
  const [query, setQuery] = useState("");
  const [touched, setTouched] = useState(false);
  const [prep, setPrep] = useState<PreparedQuery | null>(null);
  const [prepared, setPrepared] = useState<QueryDraft | null>(null);
  const [result, setResult] = useState<QueryResult | null>(null);
  const errs = validateQueryInput(category, query);
  const draft: QueryDraft = { category, query };
  const usable = confirmationUsable(prep, prepared, draft, now.getTime());
  const left = confirmSecondsLeft(prep, now.getTime());

  /** Any edit discards the confirmation: it is bound to the exact query that was prepared. */
  function edit(c: string, q: string) { setCategory(c); setQuery(q); setPrep(null); setPrepared(null); setResult(null); prepAct.clear(); sendAct.clear(); }

  async function submit(e: React.FormEvent) {
    e.preventDefault(); setTouched(true); setResult(null); setPrep(null); setPrepared(null); sendAct.clear();
    if (errs.length > 0) { focusFirstInvalid(formRef.current); return; }
    if (orgId === null) return;
    const res = await prepAct.run(() => client.post<PreparedQuery>(orgPath(orgId, "/knowledge/public-query/prepare"), { body: queryBody(category, query) }));
    if (res) { setPrep(res); setPrepared({ category, query }); }
  }
  async function send() {
    if (!prep || !usable || orgId === null) return;
    const body = confirmBody(prep);
    setPrep(null); setPrepared(null);                     // single use: the id is gone whatever the outcome
    const res = await sendAct.run(() => client.post<QueryResult>(orgPath(orgId, "/knowledge/public-query/confirm"), { body }));
    if (res) setResult(res);
  }
  const findings = result?.findings ?? [];
  return (
    <section className="au-panel" aria-label={t("AIG_tst_queryTitle")}>
      <h2 className="aig-h">{t("AIG_tst_queryTitle")}</h2>
      <form ref={formRef} className="au-stack" onSubmit={(e) => void submit(e)} noValidate>
        <div className="au-field">
          <label htmlFor="aig-t-cat">{t("AIG_tst_category")}</label>
          <select id="aig-t-cat" className="au-select au-select--field" value={category} onChange={(e) => edit(e.target.value, query)} aria-invalid={touched && errs.includes("category") ? true : undefined} aria-describedby={touched && errs.includes("category") ? "aig-t-cat-e" : undefined}>
            <option value="">{t("AIG_tst_pickCategory")}</option>
            {POLICY_CATEGORIES.map((c) => <option key={c} value={c}>{t(`AIG_cat_${c}`)}</option>)}</select>
          {touched && errs.includes("category") && <span id="aig-t-cat-e" className="au-field-error" role="alert">{t("AIG_tst_pickCategory")}</span>}
        </div>
        <div className="au-field">
          <label htmlFor="aig-t-q">{t("AIG_tst_query")}</label>
          <textarea id="aig-t-q" className="au-textarea aig-ta" dir="ltr" value={query} maxLength={ANSWER_MAX_QUERY} onChange={(e) => edit(category, e.target.value)} aria-describedby={touched && errs.includes("query") ? "aig-t-q-h aig-t-q-e" : "aig-t-q-h"} aria-invalid={touched && errs.includes("query") ? true : undefined} />
          <span id="aig-t-q-h" className="au-field-hint">{t("AIG_tst_queryHint")}</span>
          {touched && errs.includes("query") && <span id="aig-t-q-e" className="au-field-error" role="alert">{t("AIG_tst_invalidTitle")}</span>}
        </div>
        <div><Button variant="primary" type="submit" loading={prepAct.busy} disabled={(touched && errs.length > 0) || sendAct.busy}>{prepAct.busy ? t("AIG_tst_preparing") : t("AIG_tst_prepare")}</Button></div>
      </form>
      {prepAct.error && <Failure error={prepAct.error} />}
      {prep && (
        <div className="aig-result" role="region" aria-label={t("AIG_tst_confirmTitle")} aria-live="polite">
          <div className={prep.leaves_local_environment ? "ent-alert ent-alert-error" : "ent-alert ent-alert-info"} role="alert">
            <strong>{t("AIG_tst_confirmTitle")}</strong>
            <p>{prep.leaves_local_environment ? t("AIG_tst_leavesNote") : t("AIG_tst_localNote")}</p>
          </div>
          <Kv rows={[
            { label: t("AIG_tst_outbound"), value: <pre className="aig-pre" dir="ltr">{prep.outbound_query}</pre> },
            { label: t("AIG_tst_destination"), value: <Ltr mono>{prep.destination.provider} / {prep.destination.model}{prep.destination.host ? ` (${prep.destination.host})` : ""}</Ltr> },
            { label: t("AIG_tst_destLocation"), value: <ToneBadge tone={prep.leaves_local_environment ? "warning" : "success"}>{t(`AIG_loc_${prep.destination.location === "local" ? "local" : "external"}`)}</ToneBadge> },
          ]} />
          <p className="au-note">{t("AIG_tst_singleUse")}</p>
          {usable ? <p className="au-note">{t("AIG_tst_expiresIn", { n: left ?? 0 })}</p> : <p className="au-note" role="status">{t("AIG_tst_expired")}</p>}
          <div className="aig-caps">
            <Button variant="primary" type="button" loading={sendAct.busy} disabled={!usable} onClick={() => void send()}>{sendAct.busy ? t("AIG_tst_running") : t("AIG_tst_confirmSend")}</Button>
            <Button variant="secondary" type="button" disabled={sendAct.busy} onClick={() => { setPrep(null); setPrepared(null); }}>{t("AIG_tst_cancelPrepared")}</Button>
          </div>
        </div>
      )}
      {sendAct.error && <Failure error={sendAct.error} />}
      {result && (
        <div className="aig-result" aria-live="polite">
          <Untrusted />
          <Kv rows={[
            { label: t("AIG_tst_decision"), value: <ToneBadge tone={decisionTone(result.decision)}>{t(decisionLabelKey(result.decision))}</ToneBadge> },
            { label: t("AIG_tst_normalized"), value: result.normalized_query ? <span className="aig-q" style={{ maxWidth: "none" }}>{result.normalized_query}</span> : "\u2014" },
            { label: t("AIG_tst_provider"), value: result.provider ? <Ltr mono>{result.provider}</Ltr> : "\u2014" },
            { label: t("AIG_tst_model"), value: result.model ? <Ltr mono>{result.model}</Ltr> : "\u2014" },
          ]} />
          <strong>{t("AIG_tst_answer")}</strong>
          {result.answer ? <pre className="aig-pre">{result.answer}</pre> : <p className="au-note">{t("AIG_tst_noAnswer")}</p>}
          <strong>{t("AIG_tst_findings")}</strong>
          {findings.length ? <CodeChips codes={findings.map(findingText)} /> : <p className="au-note">{t("AIG_tst_noFindings")}</p>}
        </div>
      )}
    </section>
  );
}

function RetrievePanel() {
  const { t, lang, client, orgId } = useSession();
  const formRef = useRef<HTMLFormElement>(null);
  const act = useAction();
  const [url, setUrl] = useState("");
  const [purpose, setPurpose] = useState<string>("documentation");
  const [touched, setTouched] = useState(false);
  const [r, setR] = useState<RetrieveResult | null>(null);
  const errs = validateRetrieveInput(url, purpose);

  async function submit(e: React.FormEvent) {
    e.preventDefault(); setTouched(true); setR(null);
    if (errs.length > 0) { focusFirstInvalid(formRef.current); return; }
    if (orgId === null) return;
    const res = await act.run(() => client.post<RetrieveResult>(orgPath(orgId, "/knowledge/retrieve"), { body: retrieveBody(url, purpose) }));
    if (res) setR(res);
  }
  const lic = r?.license;
  const yn = (v: boolean | undefined) => (v === undefined ? "\u2014" : v ? t("AIG_tst_yes") : t("AIG_tst_no"));
  return (
    <section className="au-panel" aria-label={t("AIG_tst_retrieveTitle")}>
      <h2 className="aig-h">{t("AIG_tst_retrieveTitle")}</h2>
      <form ref={formRef} className="au-stack" onSubmit={(e) => void submit(e)} noValidate>
        <Input label={t("AIG_tst_url")} hint={t("AIG_tst_urlHint")} dir="ltr" type="url" value={url} spellCheck={false} placeholder="https://docs.example.org/page" onChange={(e) => setUrl(e.target.value)}
          error={touched && errs.includes("url") ? t("AIG_tst_invalidTitle") : undefined} />
        <div className="au-field">
          <label htmlFor="aig-t-pur">{t("AIG_tst_purpose")}</label>
          <select id="aig-t-pur" className="au-select au-select--field" value={purpose} onChange={(e) => setPurpose(e.target.value)}>
            {RETRIEVE_PURPOSES.map((p) => <option key={p} value={p}>{t(`AIG_purpose_${p}`)}</option>)}</select>
        </div>
        <div><Button variant="primary" type="submit" loading={act.busy} disabled={touched && errs.length > 0}>{act.busy ? t("AIG_tst_fetching") : t("AIG_tst_fetch")}</Button></div>
      </form>
      {act.error && <Failure error={act.error} />}
      {r && (
        <div className="aig-result" aria-live="polite">
          <Untrusted />
          {resultHasWarnings(r) && <div className="ent-alert ent-alert-error" role="alert"><strong>{t("AIG_tst_injection")} / {t("AIG_tst_secrets")}</strong>
            <CodeChips codes={[...(r.injection_findings ?? []), ...(r.secret_findings ?? [])].map(findingText)} /></div>}
          <h3 className="aig-h">{t("AIG_tst_license")}</h3>
          <Kv rows={[
            { label: t("AIG_tst_licenseIds"), value: lic?.spdx_ids?.length ? <Ltr mono>{lic.spdx_ids.join(", ")}</Ltr> : "\u2014" },
            { label: t("AIG_tst_licenseSource"), value: lic?.source ? <Ltr>{lic.source}</Ltr> : "\u2014" },
            { label: t("AIG_tst_licenseRef"), value: lic?.reference ? <ToneBadge tone={licenseDecisionTone(lic.reference)}>{lic.reference}</ToneBadge> : "\u2014" },
            { label: t("AIG_tst_licenseCode"), value: lic?.incorporation ? <ToneBadge tone={licenseDecisionTone(lic.incorporation)}>{lic.incorporation}</ToneBadge> : "\u2014" },
            { label: t("AIG_f_reasons"), value: lic?.reasons?.length ? <ul className="aig-errs">{lic.reasons.map((x, i) => <li key={i}>{x}</li>)}</ul> : "\u2014" },
          ]} />
          <h3 className="aig-h">{t("AIG_tst_provenance")}</h3>
          <Kv rows={[
            { label: t("AIG_tst_requestedUrl"), value: r.requested_url ? <Ltr mono>{r.requested_url}</Ltr> : "\u2014" },
            { label: t("AIG_tst_finalUrl"), value: r.final_url ? <Ltr mono>{r.final_url}</Ltr> : "\u2014" },
            { label: t("AIG_tst_redirects"), value: r.redirects?.length ? <Ltr mono>{r.redirects.join(" \u2192 ")}</Ltr> : "\u2014" },
            { label: t("AIG_tst_ip"), value: r.resolved_ip ? <Ltr mono>{r.resolved_ip}</Ltr> : "\u2014" },
            { label: t("AIG_tst_tls"), value: yn(r.tls_verified) },
            { label: t("AIG_tst_retrievedAt"), value: r.retrieved_at ? <bdi>{localDateTime(localeOf(lang), r.retrieved_at)}</bdi> : "\u2014" },
            { label: t("AIG_tst_contentType"), value: r.content_type ? <Ltr mono>{r.content_type}</Ltr> : "\u2014" },
            { label: t("AIG_tst_size"), value: r.size != null ? <Ltr mono>{r.size}</Ltr> : "\u2014" },
            { label: t("AIG_tst_sha"), value: r.sha256 ? <Ltr mono>{r.sha256}</Ltr> : "\u2014" },
            { label: t("AIG_tst_sourceKind"), value: r.source_kind ? <Ltr>{r.source_kind}</Ltr> : "\u2014" },
          ]} />
          <h3 className="aig-h">{t("AIG_tst_text")}</h3>
          {r.text ? <pre className="aig-pre">{r.text}</pre> : <p className="au-note">{t("AIG_tst_noAnswer")}</p>}
          <h3 className="aig-h">{t("AIG_tst_code")}</h3>
          {(r.code_blocks ?? []).length === 0 ? <p className="au-note">{t("AIG_tst_noCode")}</p>
            : (r.code_blocks ?? []).map((b, i) => (
              <div key={i}>
                <div className="aig-caps">{b.language && <span className="au-chip-static"><Ltr>{b.language}</Ltr></span>}<ToneBadge tone="warning">{t("AIG_tst_untrusted")}</ToneBadge><ToneBadge tone="neutral">{t("AIG_tst_notExecutable")}</ToneBadge></div>
                {codeBlockText(b) ? <pre className="aig-pre">{codeBlockText(b)}</pre> : b.sha256 ? <Ltr mono>{b.sha256}</Ltr> : null}
              </div>))}
        </div>
      )}
    </section>
  );
}

export function TesterTab() {
  const { t } = useSession();
  return (
    <div className="aig-page">
      <Untrusted />
      <p className="au-note">{t("AIG_tst_note")}</p>
      <div className="aig-two"><QueryPanel /><RetrievePanel /></div>
    </div>
  );
}
