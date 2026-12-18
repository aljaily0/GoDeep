"use client";
import { ApiProblemError } from "./api-client";
import { formatMinor } from "./business-logic";
import { localeOf } from "./i18n";
import { useSession } from "./session";

/**
 * Error display for the classic business endpoints. They answer `{detail: "..."}` (a server-written message) rather than
 * problem+json, so: 403 -> the localised "no permission" text, network -> localised, a plain-string detail is shown as the
 * server wrote it, structured validation arrays are replaced by a generic line (never raw JSON in the UI).
 */
export function BizProblem({ error, onRetry }: { error: ApiProblemError | Error | null; onRetry?: () => void }) {
  const { t } = useSession();
  if (!error) return null;
  const p = error instanceof ApiProblemError ? error : null;
  let text: string;
  if (!p) text = error.message;
  else if (p.status === 0) text = t("networkError");
  else if (p.status === 403) text = t("bz_forbidden");
  else if (p.detail && !p.detail.trim().startsWith("[")) text = p.detail;
  else text = p.isProblemJson && p.title ? p.title : t("bz_requestFailed");
  return (
    <div className="ent-alert ent-alert-error" role="alert">
      <strong>{text}</strong>
      {p?.correlationId && <p className="ent-meta">{t("correlationId")}: <code>{p.correlationId}</code></p>}
      {onRetry && <button type="button" className="button-secondary" onClick={onRetry}>{t("retry")}</button>}
    </div>
  );
}

/** An amount in minor units with its currency code, forced LTR so digits and the code never reorder inside Arabic text. */
export function Money({ minor, currency, sign = false }: { minor: number; currency: string; sign?: boolean }) {
  const { lang } = useSession();
  const body = formatMinor(minor, localeOf(lang));
  return <bdi dir="ltr" className="bz-money">{sign && minor > 0 ? "+" : ""}{body} {currency}</bdi>;
}
