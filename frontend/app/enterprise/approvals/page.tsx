"use client";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Button } from "../../_design-system/components/Button";
import { Drawer } from "../../_design-system/components/Drawer";
import { ConfirmDialog } from "../../_design-system/components/ConfirmDialog";
import { FilterBar, FilterChips, FilterSearch } from "../../_design-system/components/FilterBar";
import { Input } from "../../_design-system/components/Field";
import { EmptyState, LoadingState } from "../../_design-system/components/States";
import { Icon } from "../../_design-system/components/Icon";
import { useToast } from "../../_design-system/components/Toast";
import { orgPath } from "../_lib/api-client";
import { APPROVAL_STATES, ENGINEERING_PREFIX, approvalState, approvalSteps, buildQueue, consumeGate, countByState, decisionGate, filterApprovals, isSelfRequest, requestReserved, segmentCount, serverStatusFor, timeLeft } from "../_lib/approvals-logic";
import type { ApprovalSummary } from "../_lib/approvals-logic";
import { ListFooter, Ltr, UserRef, useAgeText } from "../_lib/centre-ui";
import { formatDate } from "../_lib/i18n";
import { useSession } from "../_lib/session";
import type { Approval, ApprovalDecisionIn, ApprovalRequestIn, Page } from "../_lib/types";
import { PageHeader, ProblemAlert, RequirePermission } from "../_lib/ui";
import { useAsync } from "../_lib/use-async";
import { useAutoLoad } from "../_lib/use-autoload";
import { useIdempotencyKey } from "../_lib/use-idem";
import { useNow } from "../_lib/use-now";
import { usePagedList } from "../_lib/use-paged-list";
import { JourneySteps } from "../_journey/JourneySteps";
import { ApprovalPill } from "../_journey/pills";
import "../_journey/journey.css";

// Mirrors backend CURRENT_POLICY_VERSION (enterprise_core.py). Editable in the form; backend returns 409 on mismatch.
const DEFAULT_POLICY_VERSION = "iam.v1";
const PAGE = 100, CAP = 600;

const bindingOf = (a: Approval, reason: string): ApprovalDecisionIn => ({
  operation: a.operation, target_type: a.target_type, target_id: a.target_id,
  artifact_digest: a.artifact_digest, policy_version: a.policy_version, reason,
});

/** Request form state + submit. Lives in the page (not in the drawer) so the idempotency key survives closing the drawer. */
function useRequestForm(onCreated: () => void) {
  const { t, client, orgId } = useSession();
  const toast = useToast();
  const idem = useIdempotencyKey();
  const [f, setF] = useState({ operation: "", target_type: "", target_id: "", artifact_digest: "", policy_version: DEFAULT_POLICY_VERSION, ttl: "" });
  const [busy, setBusy] = useState(false); const [err, setErr] = useState<Error | null>(null);
  const set = (k: keyof typeof f) => (e: React.ChangeEvent<HTMLInputElement>) => setF((p) => ({ ...p, [k]: e.target.value }));
  async function submit(e: React.FormEvent) {
    e.preventDefault(); if (busy || orgId === null || requestReserved(f.operation)) return;
    const body: ApprovalRequestIn = { operation: f.operation.trim(), target_type: f.target_type.trim(), target_id: f.target_id.trim(),
      artifact_digest: f.artifact_digest.trim(), policy_version: f.policy_version.trim() };
    if (f.ttl.trim()) body.ttl_seconds = Number(f.ttl);
    const key = idem.keyFor(body);
    setBusy(true); setErr(null);
    try {
      await client.post<Approval>(orgPath(orgId, "/approvals"), { body, idempotencyKey: key });
      toast.push("success", t("created")); idem.reset(); onCreated();
    } catch (e2) { setErr(e2 as Error); } finally { setBusy(false); }
  }
  return { f, setF, set, busy, err, submit };
}

function RequestDrawer({ open, onClose, form }: { open: boolean; onClose: () => void; form: ReturnType<typeof useRequestForm> }) {
  const { t, can } = useSession();
  const { f, set, busy, err, submit } = form;
  return (
    <Drawer open={open} onClose={onClose} title={t("ap_requestTitle")} closeLabel={t("ui_closePanel")}
      footer={<>
        <Button onClick={onClose}>{t("cancel")}</Button>
        <Button variant="primary" type="submit" form="ap-request-form" loading={busy} disabled={!can("tasks.create") || requestReserved(f.operation)} title={can("tasks.create") ? undefined : "tasks.create"}>{busy ? t("creating") : t("create")}</Button>
      </>}>
      <p className="au-note">{t("idemNote")}</p>
      <form id="ap-request-form" onSubmit={submit} className="au-stack">
        <Input label={t("operation")} value={f.operation} onChange={set("operation")} required pattern="[a-z][a-z0-9_.]{2,119}" dir="ltr" placeholder="agent.result.approve" error={requestReserved(f.operation) ? t("JR_ap_requestReserved") : undefined} />
        <Input label={t("targetType")} value={f.target_type} onChange={set("target_type")} required minLength={2} maxLength={80} dir="ltr" />
        <Input label={t("targetId")} value={f.target_id} onChange={set("target_id")} required maxLength={80} dir="ltr" />
        <Input label={t("artifactDigest")} value={f.artifact_digest} onChange={set("artifact_digest")} required pattern="sha256:[0-9a-f]{64}" dir="ltr" />
        <Input label={t("policyVersion")} value={f.policy_version} onChange={set("policy_version")} required maxLength={40} dir="ltr" />
        <Input label={t("ttl")} type="number" min={60} max={604800} value={f.ttl} onChange={set("ttl")} dir="ltr" />
      </form>
      <ProblemAlert error={err} />
    </Drawer>
  );
}

function Row({ label, children }: { label: string; children: React.ReactNode }) { return <><dt>{label}</dt><dd>{children}</dd></>; }

type Confirm = { a: Approval; kind: "grant" | "reject" | "consume" } | null;

function ApprovalsView() {
  const { t, lang, client, orgId, me, can } = useSession();
  const toast = useToast();
  const now = useNow();
  const age = useAgeText();
  // The queue opens on what needs a decision; the server filters by stored status, so pending requests are never hidden behind older history.
  const [state, setState] = useState("pending"); const [query, setQuery] = useState("");
  const fetched = serverStatusFor(state);
  const fetchPage = useCallback((cursor: string | null) =>
    client.get<Page<Approval>>(orgPath(orgId as number, "/approvals"), { query: { limit: PAGE, cursor, status: fetched } }), [client, orgId, fetched]);
  const list = usePagedList<Approval>(fetchPage, orgId !== null);
  useAutoLoad(list, CAP);
  const loadSummary = useCallback(() => client.get<ApprovalSummary>(orgPath(orgId as number, "/approvals/summary")), [client, orgId]);
  const summary = useAsync(loadSummary, orgId !== null);
  const reloadAll = () => { void list.reload(); void summary.reload(); };

  const [openId, setOpenId] = useState<string | null>(null);
  const [requestOpen, setRequestOpen] = useState(false);
  const [confirm, setConfirm] = useState<Confirm>(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState<string | null>(null); const [err, setErr] = useState<Error | null>(null);
  const form = useRequestForm(() => { setRequestOpen(false); reloadAll(); });

  // prefill link from the agent-execution flow: /enterprise/approvals?operation=...&target_type=... opens the request form (values are read by the form hook below)
  useEffect(() => {
    const q = new URLSearchParams(window.location.search);
    if (q.get("operation")) {
      form.setF((p) => ({ ...p, operation: q.get("operation") || "", target_type: q.get("target_type") || "",
        target_id: q.get("target_id") || "", artifact_digest: q.get("artifact_digest") || "", policy_version: q.get("policy_version") || p.policy_version }));
      setRequestOpen(true);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const counts = useMemo(() => countByState(list.items, now), [list.items, now]);
  const shown = useMemo(() => filterApprovals(list.items, state, query, now), [list.items, state, query, now]);
  const queue = useMemo(() => buildQueue(shown, now), [shown, now]);
  const selected = openId ? list.items.find((a) => a.id === openId) ?? null : null;

  async function act(a: Approval, kind: "grant" | "reject" | "consume") {
    setBusy(a.id); setErr(null);
    try {
      const updated = await client.post<Approval>(orgPath(orgId as number, `/approvals/${a.id}/${kind}`), { body: bindingOf(a, kind === "consume" ? "" : reason) });
      list.replace((x) => x.id === a.id, updated);
      void summary.reload();
      toast.push("success", kind === "consume" ? t("consumed") : t("decided")); setReason("");
    } catch (e) { setErr(e as Error); reloadAll(); } finally { setBusy(null); setConfirm(null); }
  }

  const complete = list.loaded && !list.next;
  const stateChips = APPROVAL_STATES.map((s) => ({ value: s, label: t(`ap_state_${s}`), count: segmentCount(s, fetched, complete, counts, summary.data) }));
  const filtered = state !== "pending" || query.trim() !== "";
  const clearFilters = () => { setState("pending"); setQuery(""); };
  const deadline = (a: Approval) => {
    const left = timeLeft(a, now);
    if (!left) return <span>{t("JR_ap_noDeadline")}</span>;
    return (
      <span className={`jr-deadline${left.passed ? " jr-deadline--passed" : ""}`}>
        {t("ap_expires", { t: formatDate(lang, a.expires_at) })} · {t(`JR_ap_${left.passed ? "past" : "left"}_${left.unit}`, { n: left.n })}
      </span>
    );
  };

  const renderItem = (a: Approval) => {
    const s = approvalState(a, now);
    return (
      <li key={a.id}>
        <button type="button" className={`ap-item is-${s === "pending" ? "pending" : s === "rejected" ? "rejected" : s === "granted" || s === "consumed" ? "granted" : ""}`} aria-haspopup="dialog" onClick={() => { setOpenId(a.id); setReason(""); setErr(null); }}>
          <span className="ap-op">
            <Ltr mono>{a.operation}</Ltr>
            <span className="muted"><Ltr mono>{a.target_type} / {a.target_id}</Ltr></span>
          </span>
          <span className="ap-side"><ApprovalPill state={s} />{isSelfRequest(a, me?.id ?? null) && <span className="au-badge">{t("JR_ap_yourRequest")}</span>}</span>
          <span className="ap-meta">
            <span>{t("ap_requestedByN", { n: a.requested_by })}</span>
            {s === "pending" && <span>{t("ap_waiting", { age: age(a.created_at, now) })}</span>}
            {(s === "pending" || s === "expired") && deadline(a)}
            {a.decided_by !== null && a.decided_at && <span>{t("ap_decidedByN", { n: a.decided_by })} · {formatDate(lang, a.decided_at)}</span>}
            <span><Ltr mono>{a.artifact_digest.slice(0, 19)}…</Ltr></span>
          </span>
        </button>
      </li>
    );
  };
  const section = (title: string, note: string | null, items: Approval[], id: string) => items.length === 0 ? null : (
    <section aria-labelledby={id} key={id}>
      <h2 id={id} className="au-section-title">{title} <span className="au-tab-count">{items.length}</span>{note && <small>{note}</small>}</h2>
      <ul className="ap-queue">{items.map(renderItem)}</ul>
    </section>
  );

  // ---- drawer content ----
  const drawer = (() => {
    if (!selected) return null;
    const a = selected; const s = approvalState(a, now);
    const block = decisionGate(a, me?.id ?? null, can("tasks.approve"), now);
    const why = block === "own" ? t("ownRequest") : block === "noRight" ? t("noApproveRight") : block === "reserved" ? t("JR_ap_reserved") : block === "expired" ? t("JR_ap_expiredBlock") : undefined;
    const isPendingStatus = a.status === "pending";
    const use = consumeGate(a, can("tasks.update"), now);
    const engineering = a.operation.startsWith(ENGINEERING_PREFIX);
    const execTarget = a.operation === "agent.result.approve" && a.target_type === "agent_execution";
    return (
      <Drawer open onClose={() => setOpenId(null)} size="lg" title={a.operation} closeLabel={t("ui_closePanel")}
        subtitle={<><ApprovalPill state={s} />{isSelfRequest(a, me?.id ?? null) && <span className="au-badge">{t("JR_ap_yourRequest")}</span>}<Ltr mono>{a.id}</Ltr></>}
        footer={isPendingStatus ? <>
          <Button variant="danger" disabled={busy === a.id || block !== null} onClick={() => setConfirm({ a, kind: "reject" })}>{t("reject")}</Button>
          <Button variant="primary" icon={<Icon name="check" size={16} />} disabled={busy === a.id || block !== null} onClick={() => setConfirm({ a, kind: "grant" })}>{t("grant")}</Button>
        </> : use === null || use === "noRight" ? (
          <Button disabled={busy === a.id || use !== null} onClick={() => setConfirm({ a, kind: "consume" })}>{t("consume")}</Button>
        ) : undefined}>
        <ProblemAlert error={err} />
        {s === "expired" && <div className="au-banner au-banner--warning"><Icon name="clock" /><div><strong>{t("ap_state_expired")}</strong><small>{t("ap_expiredDerived")}</small></div></div>}

        {isPendingStatus && (
          <section className="au-block ap-human" aria-labelledby="ap-decide">
            <h3 id="ap-decide">{t("ap_decisionTitle")}</h3>
            <p className="au-note" style={{ marginBottom: 8 }}>{t("ap_humanNote")}</p>
            <div className="au-field">
              <label htmlFor="ap-reason">{t("reason")}</label>
              <textarea id="ap-reason" className="au-textarea" value={reason} maxLength={1000} onChange={(e) => setReason(e.target.value)} disabled={block !== null} />
              <span className="au-field-hint">{t("ap_reasonHint")}</span>
            </div>
            {why && <p className="au-note" role="note" style={{ marginTop: 8 }}><Icon name="lock" size={14} /> {why}</p>}
          </section>
        )}
        {!isPendingStatus && a.status !== "granted" && <p className="au-note">{t("ap_notAwaiting")}</p>}
        {use === "reserved" && <p className="au-note">{engineering ? t("JR_ap_reserved") : t("reservedOp")}</p>}
        {use === "expired" && <p className="au-note">{t("JR_ap_useExpired")}</p>}
        {use === "noRight" && <p className="au-note"><Icon name="lock" size={14} /> tasks.update</p>}
        {execTarget && isPendingStatus && <p className="au-note">{t("JR_ap_producerNote")}</p>}

        <section className="au-block" aria-labelledby="ap-who">
          <h3 id="ap-who">{t("JR_ap_requester")}</h3>
          <dl className="au-kv">
            <Row label={t("JR_ap_requester")}><UserRef id={a.requested_by} meId={me?.id ?? null} /></Row>
            <Row label={t("createdAt")}>{formatDate(lang, a.created_at)}</Row>
            <Row label={t("JR_ap_deadline")}>{deadline(a)}</Row>
          </dl>
          <p className="au-note">{t("JR_ap_noRisk")}</p>
        </section>

        <section className="au-block" aria-labelledby="ap-bind">
          <h3 id="ap-bind">{t("ap_binding")}</h3>
          <dl className="au-kv">
            <Row label={t("operation")}><Ltr mono>{a.operation}</Ltr></Row>
            <Row label={t("targetType")}><Ltr mono>{a.target_type}</Ltr></Row>
            <Row label={t("targetId")}><Ltr mono>{a.target_id}</Ltr></Row>
            <Row label={t("artifactDigest").replace(/\s*\(.*$/, "")}><Ltr mono>{a.artifact_digest}</Ltr></Row>
            <Row label={t("policyVersion")}><Ltr mono>{a.policy_version}</Ltr></Row>
          </dl>
          <p className="au-note" style={{ marginTop: 8 }}>{t("ap_bindingNote")}</p>
        </section>

        <section className="au-block" aria-labelledby="ap-life">
          <h3 id="ap-life">{t("ap_lifecycle")}</h3>
          <JourneySteps label={t("ap_lifecycle")} steps={approvalSteps(a, now)} orientation="vertical" />
          {a.decided_by !== null && <p className="au-note">{t("ap_byN", { n: a.decided_by })}{me !== null && a.decided_by === me.id && <> ({t("you")})</>}</p>}
          {a.decided_at && <p className="au-note">{a.decision_reason ? <>{t("ap_reasonLabel")}: <bdi>{a.decision_reason}</bdi></> : t("ap_noReason")}</p>}
          {a.consumed_by !== null && <p className="au-note">{t("ap_step_consumed")}: {t("ap_byN", { n: a.consumed_by })}</p>}
        </section>

        <div className="au-inline">
          <Link className="au-btn au-btn--secondary au-btn--sm" href={`/enterprise/audit?q=${encodeURIComponent(a.id)}`}><Icon name="audit" size={14} />{t("ap_viewAudit")}</Link>
          {engineering && <Link className="au-btn au-btn--secondary au-btn--sm" href="/enterprise/engineering">{t("JR_ap_openEngineering")}</Link>}
          {execTarget && <Link className="au-btn au-btn--secondary au-btn--sm" href={`/enterprise/agents?execution=${encodeURIComponent(a.target_id)}`}><Icon name="agents" size={14} />{t("ap_viewExecution")}</Link>}
        </div>
      </Drawer>
    );
  })();

  const confirmA = confirm?.a ?? null;
  const confirmKind = confirm?.kind ?? "grant";

  return (
    <div className="ap-wrap">
      <PageHeader title={t("nav_approvals")} description={t("ap_subtitle")}>
        <Button onClick={reloadAll} loading={list.loading && list.loaded} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
        <Button variant="primary" icon={<Icon name="plus" size={16} />} onClick={() => setRequestOpen(true)}>{t("ap_new")}</Button>
      </PageHeader>

      <FilterBar label={t("JR_ap_queue")}
        summary={list.loaded ? t("ui_showing", { n: shown.length, m: list.items.length }) : undefined}
        actions={filtered ? <Button size="sm" variant="ghost" onClick={clearFilters}>{t("ui_clear")}</Button> : undefined}>
        <div className="au-filter">
          <FilterChips label={t("ap_state")} value={state} onChange={setState} options={stateChips} allLabel={{ value: "", label: t("allStatuses"), count: segmentCount("", fetched, complete, counts, summary.data) }} />
        </div>
        <FilterSearch label={t("ap_search")} value={query} onChange={setQuery} placeholder={t("ui_searchPh")} />
      </FilterBar>
      {summary.data && <p className="jr-note">{t("JR_ap_serverTotals", { pending: summary.data.counts.pending ?? 0, granted: summary.data.counts.granted ?? 0, rejected: summary.data.counts.rejected ?? 0 })}</p>}

      <ProblemAlert error={summary.error} onRetry={() => void summary.reload()} />
      <ProblemAlert error={list.error} onRetry={() => void list.reload()} />
      {!selected && <ProblemAlert error={err} />}
      {!list.loaded && list.loading ? <LoadingState label={t("loading")} />
        : list.loaded && shown.length === 0 && query.trim() === "" && state === "pending" && !list.next ? <EmptyState icon="approvals" title={t("JR_ap_noneNeeding")} />
        : list.loaded && list.items.length === 0 && state === "" ? <EmptyState icon="approvals" title={t("empty")} />
        : list.loaded && shown.length === 0 ? <EmptyState icon="filter" title={t("ap_emptyFiltered")} action={filtered ? <Button size="sm" onClick={clearFilters}>{t("ui_clear")}</Button> : undefined} />
        : list.loaded && <>
          {section(t("ap_sec_needs"), t("ap_sec_needsNote"), queue.needsDecision, "ap-needs")}
          {section(t("ap_sec_use"), null, queue.awaitingUse, "ap-use")}
          {section(t("ap_sec_closed"), t("ap_sec_closedNote"), queue.closed, "ap-closed")}
        </>}
      {list.loaded && list.next && list.items.length >= CAP && <div className="au-banner au-banner--info"><Icon name="info" /><div><small>{t("ap_truncated", { n: list.items.length })}</small></div></div>}
      {list.items.length > 0 && <ListFooter shown={shown.length} total={list.items.length} next={list.next} loading={list.loading} onMore={list.loadMore} note={t("JR_ap_loadedNote", { n: list.items.length })} />}

      {drawer}
      <RequestDrawer open={requestOpen} onClose={() => setRequestOpen(false)} form={form} />
      <ConfirmDialog open={confirm !== null} busy={busy !== null && confirmA !== null && busy === confirmA.id}
        tone={confirmKind === "reject" ? "danger" : "primary"}
        title={confirmKind === "grant" ? t("ap_confirmGrantTitle") : confirmKind === "reject" ? t("ap_confirmRejectTitle") : t("ap_confirmConsumeTitle")}
        confirmLabel={confirmKind === "grant" ? t("ap_confirmGrantBtn") : confirmKind === "reject" ? t("ap_confirmRejectBtn") : t("consume")}
        cancelLabel={t("cancel")} onCancel={() => setConfirm(null)} onConfirm={() => confirmA && void act(confirmA, confirmKind)}>
        {confirmA && (confirmKind === "consume" ? <p>{t("consumeConfirm")}</p> : <div className="au-stack">
          <p>{t("ap_confirmBody")}</p>
          <dl className="au-kv">
            <Row label={t("operation")}><Ltr mono>{confirmA.operation}</Ltr></Row>
            <Row label={t("target")}><Ltr mono>{confirmA.target_type} / {confirmA.target_id}</Ltr></Row>
            <Row label={t("ap_reasonLabel")}>{reason.trim() || t("ap_noReason")}</Row>
          </dl>
          <p className="au-note">{t("ap_confirmAudit")}</p>
        </div>)}
      </ConfirmDialog>
    </div>
  );
}

export default function ApprovalsPage() {
  return <RequirePermission permission="tasks.read"><ApprovalsView /></RequirePermission>;
}
