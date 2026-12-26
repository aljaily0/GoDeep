"use client";
import { useEffect, useState } from "react";
import { Button } from "../../../_design-system/components/Button";
import { ConfirmDialog } from "../../../_design-system/components/ConfirmDialog";
import { useToast } from "../../../_design-system/components/Toast";
import { orgPath } from "../../_lib/api-client";
import { Ltr } from "../../_lib/centre-ui";
import { actionNeedsDiffDigest, buildActionRequest, validateActionInput, visibleActions } from "../../_lib/engineering-logic";
import type { ActionId, ActionSpec, ChangesDoc, Journey } from "../../_lib/engineering-logic";
import { useSession } from "../../_lib/session";
import { ProblemAlert } from "../../_lib/ui";
import { toProblem } from "../../_lib/use-async";
import { useAction } from "../../_lib/use-action";
import { useIdempotencyKey } from "../../_lib/use-idem";
import type { ApiProblemError } from "../../_lib/api-client";

/** Loads the digest of the change the reviewer is about to accept; the digest sent is exactly this one, never a computed one. */
function useDiffDigest(journey: Journey, enabled: boolean) {
  const { client, orgId } = useSession();
  const eid = journey.execution?.execution_id ?? journey.latest_execution_id;
  const [state, setState] = useState<{ status: "idle" | "loading" | "ready" | "error"; digest: string | null; files: number; error: ApiProblemError | null }>({ status: "idle", digest: null, files: 0, error: null });
  useEffect(() => {
    if (!enabled || orgId === null || eid === null || eid === undefined) { setState({ status: "idle", digest: null, files: 0, error: null }); return; }
    let cancelled = false;
    setState({ status: "loading", digest: null, files: 0, error: null });
    client.get<ChangesDoc>(orgPath(orgId, `/engineering/executions/${eid}/changes`)).then(
      (c) => { if (!cancelled) setState({ status: c.diff_sha256 ? "ready" : "error", digest: c.diff_sha256 || null, files: c.files?.length ?? 0, error: null }); },
      (e) => { if (!cancelled) setState({ status: "error", digest: null, files: 0, error: toProblem(e) }); });
    return () => { cancelled = true; };
  }, [client, orgId, eid, enabled]);
  return state;
}

function ActionDialog({ spec, journey, idem, onClose, onDone }: { spec: ActionSpec; journey: Journey; idem: ReturnType<typeof useIdempotencyKey>; onClose: () => void; onDone: () => void }) {
  const { t, client, orgId } = useSession();
  const toast = useToast();
  const act = useAction();
  const [text, setText] = useState("");
  const [touched, setTouched] = useState(false);
  const needsDigest = actionNeedsDiffDigest(spec.id);
  const digest = useDiffDigest(journey, needsDigest);
  const check = validateActionInput(spec.id, text);
  const inputErr = touched && check !== "ok" ? t(`ENG_act_err_${check}`) : "";
  const blocked = needsDigest && digest.status !== "ready";

  async function confirm() {
    setTouched(true);
    const built = buildActionRequest(spec.id, journey, text, { diffSha256: digest.digest });
    if (!built.ok) { if (built.code === "missing_context") act.run(async () => { throw new Error(t("ENG_act_err_missing_context")); }); return; }
    if (orgId === null) return;
    const { path, body } = built.request;
    const key = idem.keyFor({ path, body });
    const res = await act.run(async () => { await client.post(orgPath(orgId, path), { body, idempotencyKey: key }); return true; });
    if (res === undefined) return;       // error is shown in the dialog; the key is kept so a retry of the same body is idempotent
    idem.reset();
    toast.push("success", t("ENG_act_done"));
    onDone();
    onClose();
  }

  return (
    <ConfirmDialog open title={t(`ENG_act_${spec.id}`)} tone={spec.tone} confirmLabel={t("ENG_act_confirm")} cancelLabel={t("cancel")}
      busy={act.busy} onCancel={onClose} onConfirm={() => { if (!blocked) void confirm(); }}>
      <div className="eng-dialog-stack">
        <p className="eng-text">{t(`ENG_actd_${spec.id}`)}</p>
        {spec.irreversible && <p className="eng-text"><strong>{t("ENG_act_irreversible")}</strong></p>}
        {spec.input && (
          <div className="au-field">
            <label htmlFor="eng-act-input">{t(`ENG_act_input_${spec.input.field}`)}</label>
            <textarea id="eng-act-input" className="au-textarea" value={text} maxLength={spec.input.max} required={spec.input.required}
              aria-invalid={inputErr ? true : undefined} aria-describedby={inputErr ? "eng-act-input-err" : undefined}
              onChange={(e) => setText(e.target.value)} onBlur={() => setTouched(true)} />
            {inputErr && <span id="eng-act-input-err" className="eng-field-error" role="alert">{inputErr}</span>}
          </div>
        )}
        {needsDigest && (
          <div>
            <strong>{t("ENG_act_digest")}</strong>
            {digest.status === "loading" && <p className="eng-muted" role="status">{t("ENG_act_digestLoading")}</p>}
            {digest.status === "ready" && <p className="eng-muted"><Ltr mono>{digest.digest}</Ltr></p>}
            {digest.status === "error" && <><p className="eng-field-error" role="alert">{t("ENG_act_digestFail")}</p><ProblemAlert error={digest.error} /></>}
          </div>
        )}
        <ProblemAlert error={act.error} />
      </div>
    </ConfirmDialog>
  );
}

/** Renders exactly the actions in `journey.available_actions`; permissions only disable a button, the backend decides. */
export function ActionBar({ journey, onDone }: { journey: Journey; onDone: () => void }) {
  const { t, can } = useSession();
  const [open, setOpen] = useState<ActionId | null>(null);
  const idem = useIdempotencyKey();      // lives here so closing and reopening the dialog keeps the key of an unfinished submission
  const actions = visibleActions(journey);
  const openSpec = open ? actions.find((a) => a.id === open) : undefined;
  return (
    <section className="eng-actions" aria-label={t("ENG_actionsTitle")}>
      <h2>{t("ENG_actionsTitle")}</h2>
      {actions.length === 0 && <span className="eng-muted">{t("ENG_actionsNone")}</span>}
      {actions.map((a) => {
        const allowed = can(a.permission);
        return (
          <Button key={a.id} variant={a.tone === "danger" ? "danger" : "primary"} disabled={!allowed}
            title={allowed ? undefined : t("ENG_act_noPerm", { p: a.permission })} onClick={() => setOpen(a.id)}>
            {t(`ENG_act_${a.id}`)}
          </Button>
        );
      })}
      {openSpec && <ActionDialog key={openSpec.id} spec={openSpec} journey={journey} idem={idem} onClose={() => setOpen(null)} onDone={onDone} />}
    </section>
  );
}
