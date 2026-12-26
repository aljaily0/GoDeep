"use client";
import { useCallback, useState } from "react";
import { Badge, toneForStatus } from "../_design-system/components/Badge";
import { Button } from "../_design-system/components/Button";
import { ConfirmDialog } from "../_design-system/components/ConfirmDialog";
import { Drawer } from "../_design-system/components/Drawer";
import { Icon } from "../_design-system/components/Icon";
import { LoadingState } from "../_design-system/components/States";
import { companyPath } from "../enterprise/_lib/api-client";
import { BizProblem } from "../enterprise/_lib/biz-ui";
import { UserRef } from "../enterprise/_lib/centre-ui";
import { formatDate } from "../enterprise/_lib/i18n";
import { canCompleteAfterReview, canReviewTask, priorityText, statusText, taskOutputMarkdown } from "../enterprise/_lib/legacy-ops-logic";
import type { LegacyTask, TaskComment } from "../enterprise/_lib/legacy-ops-logic";
import { localeOf } from "../enterprise/_lib/i18n";
import { useSession } from "../enterprise/_lib/session";
import { useAction } from "../enterprise/_lib/use-action";
import { useAsync } from "../enterprise/_lib/use-async";

const PRIORITY_TONE: Record<string, "neutral" | "info" | "warning" | "error"> = { low: "neutral", medium: "info", high: "warning", urgent: "error" };

/** Detail of one legacy task: description, saved outputs/comments (loaded on open), review and completion actions. */
export function TaskDrawer({ task, onClose, onChanged, onToast }: { task: LegacyTask; onClose: () => void; onChanged: () => void; onToast: (message: string) => void }) {
  const { t, lang, client, orgId, role, can, me } = useSession();
  const act = useAction();
  const [confirmComplete, setConfirmComplete] = useState(false);
  const path = (suffix: string) => companyPath(orgId as number, `/tasks/${task.id}${suffix}`);
  const fetchComments = useCallback(() => client.get<TaskComment[]>(path("/comments")), [client, orgId, task.id]); // eslint-disable-line react-hooks/exhaustive-deps
  const comments = useAsync(fetchComments, orgId !== null);
  const rows = comments.data ?? [];
  const reviewer = canReviewTask(can, role, task, me?.id);
  const completer = canCompleteAfterReview(can, task);

  async function review(action: "approve" | "reject") {
    const r = await act.run(() => client.post(path(`/${action}`)));
    if (r === undefined) return;
    onToast(t(action === "approve" ? "ops_m_approved" : "ops_m_rejected")); onChanged(); onClose();
  }
  async function complete() {
    const r = await act.run(() => client.post<{ message?: string }>(path("/complete-after-review")));
    setConfirmComplete(false);
    if (r === undefined) return;
    onToast(r.message || t("ops_m_completed")); onChanged(); onClose();
  }
  function download() {
    if (!rows.length) return;
    const md = taskOutputMarkdown(task, rows, {
      taskNo: t("ops_md_taskNo"), status: t("ops_f_status"), priority: t("priority"), description: t("ops_d_desc"), noDescription: t("ops_d_noDesc"),
      outputs: t("ops_d_outputs"), user: t("ops_md_user"), noTime: t("ops_h_noTime"),
    }, { status: statusText(task.status, t), priority: priorityText(task.priority, t) }, (iso) => new Date(iso).toLocaleString(localeOf(lang)));
    const blob = new Blob(["\uFEFF", md], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob); const a = document.createElement("a");
    a.href = url; a.download = `task-${task.id}-output.md`; document.body.appendChild(a); a.click(); a.remove(); URL.revokeObjectURL(url);
  }

  return (
    <>
      <Drawer open onClose={onClose} size="lg" title={task.title} closeLabel={t("ui_closePanel")}
        subtitle={<><Badge tone={toneForStatus(task.status)}>{statusText(task.status, t)}</Badge><Badge tone={PRIORITY_TONE[task.priority] ?? "neutral"}>{priorityText(task.priority, t)}</Badge><bdi dir="ltr">#{task.id}</bdi></>}
        footer={(reviewer || completer) ? <>
          {reviewer && <Button variant="danger" disabled={act.busy} onClick={() => void review("reject")}>{t("ops_d_reject")}</Button>}
          {reviewer && <Button variant="primary" loading={act.busy} icon={<Icon name="check" size={16} />} onClick={() => void review("approve")}>{t("ops_d_approve")}</Button>}
          {completer && <Button variant="primary" disabled={act.busy} icon={<Icon name="check" size={16} />} onClick={() => setConfirmComplete(true)}>{t("ops_d_complete")}</Button>}
        </> : undefined}>
        <BizProblem error={act.error} />
        <section className="au-block" aria-labelledby="od-desc"><h3 id="od-desc">{t("ops_d_desc")}</h3>
          <p className="ops-desc" dir="auto">{task.description || t("ops_d_noDesc")}</p></section>
        <dl className="au-kv">
          <dt>{t("ops_due")}</dt><dd>{task.due_at ? formatDate(lang, task.due_at) : t("ops_noDue")}</dd>
          <dt>{t("ops_d_createdBy")}</dt><dd><UserRef id={task.created_by} meId={me?.id} /></dd>
          <dt>{t("ops_d_assigned")}</dt><dd>{task.assigned_to === null ? t("ops_d_unassigned") : <UserRef id={task.assigned_to} meId={me?.id} />}</dd>
        </dl>
        {task.status === "pending" && !reviewer && <p className="au-note"><Icon name="lock" size={14} /> {t("ops_d_reviewNote")}</p>}
        <section className="au-block" aria-labelledby="od-out">
          <div className="ops-block-head"><h3 id="od-out">{t("ops_d_outputs")}</h3>
            <Button size="sm" onClick={download} disabled={rows.length === 0}>{t("ops_d_download")}</Button></div>
          {comments.status === "loading" && !comments.data ? <LoadingState label={t("ops_d_loadingOutputs")} />
            : <BizProblem error={comments.error} onRetry={() => void comments.reload()} />}
          {comments.data && rows.length === 0 && <p className="au-note">{t("ops_d_outputsEmpty")}</p>}
          <ul className="ops-comments">{rows.map((c) => (
            <li key={c.id}><strong>{c.full_name || t("ops_md_user")} <span className="au-note">· {c.created_at ? formatDate(lang, c.created_at) : t("ops_h_noTime")}</span></strong>
              <pre className="au-pre" dir="auto">{c.body}</pre></li>))}</ul>
        </section>
      </Drawer>
      <ConfirmDialog open={confirmComplete} title={t("ops_d_complete")} confirmLabel={t("ops_c_run")} cancelLabel={t("cancel")} busy={act.busy}
        onConfirm={() => void complete()} onCancel={() => setConfirmComplete(false)}>{t("ops_c_complete")}</ConfirmDialog>
    </>
  );
}
