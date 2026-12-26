"use client";
import { useCallback, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";
import { Avatar } from "../../_design-system/components/Avatar";
import { Badge } from "../../_design-system/components/Badge";
import { Button } from "../../_design-system/components/Button";
import { ConfirmDialog } from "../../_design-system/components/ConfirmDialog";
import { DataTable } from "../../_design-system/components/DataTable";
import type { Column } from "../../_design-system/components/DataTable";
import { Dialog } from "../../_design-system/components/Dialog";
import { Input } from "../../_design-system/components/Field";
import { Icon } from "../../_design-system/components/Icon";
import { SectionHeader } from "../../_design-system/components/Header";
import { SkeletonGroup } from "../../_design-system/components/Skeleton";
import { StatusPill } from "../../_design-system/components/StatusPill";
import { EmptyState } from "../../_design-system/components/States";
import { useToast } from "../../_design-system/components/Toast";
import { companyPath } from "../_lib/api-client";
import { Ltr, UserRef } from "../_lib/centre-ui";
import { formatDate } from "../_lib/i18n";
import { PostureStrip, RightsPanel, Why } from "../_governance/parts";
import "../_governance/governance.css";
import {
  EXPIRY_CHOICES_HOURS, acceptLink, checkInvite, directoryCounts, inviteBody, inviteRoleOptions, memberActionBlock, memberFailureKey, memberRights,
  memberStatusOf, memberStatusTone, parseInvitationCreated, parseInvitations, parseMembers, revokeBlock, statusBody,
} from "../_lib/members-logic";
import type { InvitationCreated, InvitationRow, InviteRole, MemberRow } from "../_lib/members-logic";
import { useSession } from "../_lib/session";
import { PageHeader, ProblemAlert, RequirePermission } from "../_lib/ui";
import { useAction } from "../_lib/use-action";
import { useAsync } from "../_lib/use-async";
import { ApiProblemError } from "../_lib/api-client";

type TFn = (k: string, p?: Record<string, string | number>) => string;
const roleLabel = (t: TFn, r: string) => { const k = `mb_role_${r}`; const v = t(k); return v === k ? r : v; };

/** One-time secret display. Closing is only possible after the user states the link was saved (Esc/backdrop follow the same rule). */
function TokenDialog({ created, onClose }: { created: InvitationCreated; onClose: () => void }) {
  const { t, lang } = useSession();
  const [ack, setAck] = useState(false);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);
  const link = acceptLink(window.location.origin, created.token);
  const exp = formatDate(lang, created.expires_at);
  async function copy(text: string) {
    try { await navigator.clipboard.writeText(text); setNote({ ok: true, text: t("mb_copied") }); }
    catch { setNote({ ok: false, text: t("mb_copyFail") }); }
  }
  return (
    <Dialog open title={t("mb_tokT")} onClose={() => { if (ack) onClose(); }}
      actions={<Button variant="primary" disabled={!ack} onClick={onClose}>{t("mb_tokClose")}</Button>}>
      <div className="au-stack">
        <div className="au-banner au-banner--warning" role="alert"><Icon name="alert" /><div><strong>{t("mb_tokWarn", { who: created.email })}</strong></div></div>
        <p className="au-note">{t("mb_tokFor", { who: created.email, role: roleLabel(t, created.role), exp })}</p>
        <div className="au-field">
          <label htmlFor="mb-link">{t("mb_tokLink")}</label>
          <textarea id="mb-link" className="au-input mb-secret" readOnly dir="ltr" rows={3} value={link} onFocus={(e) => e.currentTarget.select()} />
          <div><Button size="sm" onClick={() => void copy(link)}>{t("mb_copy")}</Button>{" "}
            <Button size="sm" variant="ghost" onClick={() => void copy(created.token)}>{t("mb_copyRaw")}</Button></div>
          {note && <span className={note.ok ? "au-field-hint" : "au-field-error"} role="status">{note.text}</span>}
        </div>
        <label className="mb-ack"><input type="checkbox" checked={ack} onChange={(e) => setAck(e.target.checked)} /> <span>{t("mb_tokAck")}</span></label>
      </div>
    </Dialog>
  );
}

function InviteForm({ onCreated }: { onCreated: (c: InvitationCreated) => void }) {
  const { t, client, orgId, can } = useSession();
  const roles = useMemo(() => inviteRoleOptions(can), [can]);
  const [email, setEmail] = useState(""); const [role, setRole] = useState<InviteRole>("viewer"); const [hours, setHours] = useState(168);
  const [touched, setTouched] = useState(false);
  const act = useAction();
  const emailRef = useRef<HTMLInputElement>(null);
  const check = checkInvite(email, role, roles);
  if (roles.length === 0) return <p className="au-note"><Icon name="lock" size={14} /> {t("mb_noInvite")}</p>;
  async function submit(e: FormEvent) {
    e.preventDefault(); setTouched(true);
    if (check !== "ok") { emailRef.current?.focus(); return; }
    if (act.busy || orgId === null) return;
    const res = await act.run(async () => {
      const body = await client.post<unknown>(companyPath(orgId, "/invitations"), { body: inviteBody(email, role, hours) });
      const c = parseInvitationCreated(body);
      if (!c) throw new ApiProblemError(0, { title: "Invalid response" });
      return c;
    });
    if (res) { setEmail(""); setTouched(false); onCreated(res); }
  }
  const hint = act.error ? memberFailureKey(act.error.status) : null;
  return (
    <form className="au-stack mb-form" onSubmit={(e) => void submit(e)} noValidate aria-label={t("mb_inviteH")}>
      <Input ref={emailRef} label={t("mb_email")} type="email" dir="ltr" autoComplete="off" value={email} onChange={(e) => setEmail(e.target.value)}
        hint={t("mb_emailHint")} error={touched && check !== "ok" ? t(`mb_err_${check}`) : undefined} />
      <div className="mb-row">
        <div className="au-field"><label htmlFor="mb-role">{t("mb_role")}</label>
          <select id="mb-role" className="au-select au-select--field" value={role} onChange={(e) => setRole(e.target.value as InviteRole)}>
            {roles.map((r) => <option key={r} value={r}>{roleLabel(t, r)}</option>)}
          </select>
          {!roles.includes("admin") && <span className="au-field-hint">{t("mb_roleHintAdmin")}</span>}
        </div>
        <div className="au-field"><label htmlFor="mb-exp">{t("mb_expiry")}</label>
          <select id="mb-exp" className="au-select au-select--field" value={hours} onChange={(e) => setHours(Number(e.target.value))}>
            {EXPIRY_CHOICES_HOURS.map((h) => <option key={h} value={h}>{t(`mb_exp_${h}`)}</option>)}
          </select>
        </div>
      </div>
      <p className="au-note">{t("mb_noMailer")}</p>
      {hint && <div className="au-banner au-banner--error" role="alert"><Icon name="alert" /><div><strong>{t(hint)}</strong></div></div>}
      <ProblemAlert error={act.error} />
      <div><Button variant="primary" type="submit" loading={act.busy} icon={<Icon name="users" size={16} />}>{act.busy ? t("mb_sending") : t("mb_send")}</Button></div>
    </form>
  );
}

function MembersView() {
  const { t, lang, client, orgId, can, me, role } = useSession();
  const toast = useToast();
  const canRead = orgId !== null && can("members.read");
  const membersFn = useCallback(async () => {
    const m = parseMembers(await client.get<unknown>(companyPath(orgId as number, "/members")));
    if (!m) throw new ApiProblemError(0, { title: "Invalid response" });
    return m;
  }, [client, orgId]);
  const invitesFn = useCallback(async () => {
    const i = parseInvitations(await client.get<unknown>(companyPath(orgId as number, "/invitations")));
    if (!i) throw new ApiProblemError(0, { title: "Invalid response" });
    return i;
  }, [client, orgId]);
  const members = useAsync(membersFn, canRead);
  const invites = useAsync(invitesFn, canRead);
  const [created, setCreated] = useState<InvitationCreated | null>(null);
  const [statusDlg, setStatusDlg] = useState<{ m: MemberRow; active: boolean } | null>(null);
  const [revokeDlg, setRevokeDlg] = useState<InvitationRow | null>(null);
  const act = useAction();
  const who = (m: MemberRow) => m.full_name ? `${m.full_name} (${m.email})` : m.email;

  async function changeStatus() {
    if (!statusDlg || orgId === null) return;
    const { m, active } = statusDlg;
    const r = await act.run(() => client.patch<unknown>(companyPath(orgId, `/members/${m.user_id}/status`), { body: statusBody(active) }));
    if (r !== undefined) { toast.push("success", t(active ? "mb_doneReact" : "mb_doneSuspend")); setStatusDlg(null); await members.reload(); }
  }
  async function revoke() {
    if (!revokeDlg || orgId === null) return;
    const inv = revokeDlg;
    const r = await act.run(() => client.del<unknown>(companyPath(orgId, `/invitations/${inv.id}`)));
    if (r !== undefined) { toast.push("success", t("mb_doneRevoke")); setRevokeDlg(null); await invites.reload(); }
  }
  const statusHint = statusDlg ? memberFailureKey(act.error?.status ?? 0) : null;

  const inviteCols: Column<InvitationRow>[] = [
    { key: "email", header: t("mb_colEmail"), cell: (i) => <Ltr>{i.email}</Ltr> },
    { key: "role", header: t("mb_colRole"), cell: (i) => <Badge>{roleLabel(t, i.role)}</Badge> },
    { key: "status", header: t("mb_colStatus"), cell: (i) => <span className="gv-pills">
      {i.status === "pending" && <StatusPill tone="info" icon="users" label={t("GV_invited")} />}
      <StatusPill tone={i.status === "pending" ? "warning" : "neutral"} label={t(i.status === "pending" ? "mb_pending" : "mb_expired")} /></span> },
    { key: "exp", header: t("mb_colExpires"), cell: (i) => formatDate(lang, i.expires_at) },
    { key: "by", header: t("mb_colInvitedBy"), cell: (i) => <UserRef id={i.invited_by} meId={me?.id} /> },
    { key: "act", header: t("mb_colActions"), cell: (i) => {
      const block = revokeBlock(can, i);
      if (!block) return <Button size="sm" variant="danger" onClick={() => { act.clear(); setRevokeDlg(i); }}>{t("mb_revoke")}<span className="au-sr-only"> {i.email}</span></Button>;
      return <Why>{t(block === "permission" ? "GV_why_rev_permission" : block === "admin_permission" ? "GV_why_rev_admin" : "GV_why_rev_done")}</Why>;
    } },
  ];
  const refresh = () => { void members.reload(); void invites.reload(); };
  const counts = members.data ? directoryCounts(members.data, invites.data) : null;

  return (
    <div className="gv-page">
      <PageHeader title={t("mb_title")} description={t("mb_subtitle")}>
        <Button onClick={refresh} icon={<Icon name="refresh" size={16} />}>{t("refresh")}</Button>
      </PageHeader>

      {counts && <PostureStrip label={t("GV_dir_label")} items={[
        { id: "total", label: t("GV_dir_total"), icon: "users", value: counts.total },
        { id: "active", label: t("GV_dir_active"), icon: "check", value: counts.active },
        { id: "suspended", label: t("GV_dir_suspended"), icon: "lock", value: counts.suspended },
        ...(counts.pending === null ? [] : [{ id: "pending", label: t("GV_dir_pending"), icon: "inbox" as const, value: counts.pending }]),
      ]} />}

      <div className="gv-split">
        <section className="au-panel" aria-labelledby="mb-members-h">
          <SectionHeader id="mb-members-h" title={t("mb_membersH")} />
          <ProblemAlert error={members.error} onRetry={() => void members.reload()} />
          {members.status === "loading" && !members.data ? <SkeletonGroup label={t("loading")} lines={4} />
            : members.data && members.data.length === 0 ? <EmptyState icon="users" title={t("mb_emptyMembers")} />
            : members.data ? (
              <ul className="gv-people" aria-label={t("mb_membersH")}>
                {members.data.map((m) => {
                  const s = memberStatusOf(m);
                  const block = memberActionBlock(can, me?.id, m);
                  const name = m.full_name || m.email;
                  return (
                    <li key={m.user_id} className={`gv-person${s === "suspended" ? " gv-person--suspended" : ""}`}>
                      <div className="gv-person-head">
                        <Avatar name={name} decorative />
                        <div className="gv-person-id"><strong><bdi>{name}</bdi></strong>{m.full_name && <span><Ltr>{m.email}</Ltr></span>}</div>
                      </div>
                      <div className="gv-pills">
                        <Badge tone={m.role === "owner" ? "accent" : "neutral"}>{roleLabel(t, m.role)}</Badge>
                        <StatusPill tone={memberStatusTone(s)} label={t(s === "active" ? "mb_active" : s === "suspended" ? "mb_suspended" : "mb_statusOther")} />
                        {m.user_id === me?.id && <Badge tone="accent">{t("mb_you")}</Badge>}
                      </div>
                      <div className="gv-person-foot">
                        {block ? <Why>{t(`GV_why_${block}`)}</Why>
                          : s === "active"
                            ? <Button size="sm" variant="danger" onClick={() => { act.clear(); setStatusDlg({ m, active: false }); }}>{t("mb_suspend")}<span className="au-sr-only"> {name}</span></Button>
                            : <Button size="sm" onClick={() => { act.clear(); setStatusDlg({ m, active: true }); }}>{t("mb_reactivate")}<span className="au-sr-only"> {name}</span></Button>}
                      </div>
                    </li>
                  );
                })}
              </ul>
            ) : null}
          {!can("members.suspend") && <p className="au-note mb-note"><Icon name="lock" size={14} /> {t("mb_ownerOnlyNote")}</p>}
        </section>

        <div className="gv-page">
          <section className="au-panel" aria-labelledby="mb-invite-h">
            <SectionHeader id="mb-invite-h" title={t("mb_inviteH")} />
            <InviteForm onCreated={(c) => { setCreated(c); toast.push("success", t("mb_inviteDone")); void invites.reload(); }} />
          </section>
          <RightsPanel rights={memberRights(can)} role={roleLabel(t, role)} />
        </div>
      </div>

      <section className="au-panel" aria-labelledby="mb-pending-h">
        <SectionHeader id="mb-pending-h" title={t("mb_invitesH")} />
        <ProblemAlert error={invites.error} onRetry={() => void invites.reload()} />
        {invites.status === "loading" && !invites.data ? <SkeletonGroup label={t("loading")} lines={2} />
          : invites.data && invites.data.length === 0 ? <EmptyState icon="inbox" title={t("mb_emptyInvites")} />
          : invites.data ? <DataTable caption={t("mb_invitesH")} columns={inviteCols} rows={invites.data} rowKey={(i) => i.id} /> : null}
      </section>

      {created && <TokenDialog created={created} onClose={() => setCreated(null)} />}

      <ConfirmDialog open={statusDlg !== null} busy={act.busy} tone={statusDlg?.active ? "primary" : "danger"} cancelLabel={t("cancel")}
        title={statusDlg?.active ? t("mb_confirmReactT") : t("mb_confirmSuspendT")} confirmLabel={statusDlg?.active ? t("mb_reactivate") : t("mb_suspend")}
        onCancel={() => { if (!act.busy) setStatusDlg(null); }} onConfirm={() => void changeStatus()}>
        <div className="au-stack">
          {statusDlg && <p>{t(statusDlg.active ? "mb_confirmReactB" : "mb_confirmSuspendB", { who: who(statusDlg.m) })}</p>}
          {statusHint && <div className="au-banner au-banner--error" role="alert"><Icon name="alert" /><div><strong>{t(statusHint)}</strong></div></div>}
          <ProblemAlert error={act.error} />
        </div>
      </ConfirmDialog>

      <ConfirmDialog open={revokeDlg !== null} busy={act.busy} tone="danger" cancelLabel={t("cancel")}
        title={t("mb_confirmRevokeT")} confirmLabel={t("mb_revoke")}
        onCancel={() => { if (!act.busy) setRevokeDlg(null); }} onConfirm={() => void revoke()}>
        <div className="au-stack">
          {revokeDlg && <p>{t("mb_confirmRevokeB", { who: revokeDlg.email })}</p>}
          <ProblemAlert error={act.error} />
        </div>
      </ConfirmDialog>
    </div>
  );
}

export default function MembersPage() {
  return <RequirePermission permission="members.read"><MembersView /></RequirePermission>;
}
