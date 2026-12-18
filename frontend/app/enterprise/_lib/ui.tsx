"use client";
import { ApiProblemError } from "./api-client";
import { PageHeader as DsPageHeader } from "../../_design-system/components/Header";
import { useSession } from "./session";

/** RFC 9457 problem display: title + detail + correlation id (+ field errors). */
export function ProblemAlert({ error, onRetry }: { error: ApiProblemError | Error | null; onRetry?: () => void }) {
  const { t } = useSession();
  if (!error) return null;
  const p = error instanceof ApiProblemError ? error : null;
  const title = p ? (p.status === 0 ? t("networkError") : p.title) : error.message;
  return (
    <div className="ent-alert ent-alert-error" role="alert">
      <strong>{p && p.status ? `${p.status} · ` : ""}{title}</strong>
      {p?.detail && <p>{p.detail}</p>}
      {p?.errors && p.errors.length > 0 && (
        <details open><summary>{t("fieldErrors")}</summary>
          <ul>{p.errors.map((e, i) => <li key={i}><code>{e.loc.join(".")}</code>: {e.msg}</li>)}</ul>
        </details>
      )}
      {p?.code && <p className="ent-meta">{t("errorCode")}: <code>{p.code}</code></p>}
      {p?.correlationId && <p className="ent-meta">{t("correlationId")}: <code>{p.correlationId}</code></p>}
      {onRetry && <button type="button" className="button-secondary" onClick={onRetry}>{t("retry")}</button>}
    </div>
  );
}

export function Loading() {
  const { t } = useSession();
  return <p className="ent-loading" role="status" aria-live="polite"><span className="spinner" aria-hidden="true" /> {t("loading")}</p>;
}

export function Empty({ text }: { text?: string }) {
  const { t } = useSession();
  return <p className="muted ent-empty">{text ?? t("empty")}</p>;
}

export function Notice({ kind = "ok", children }: { kind?: "ok" | "info"; children: React.ReactNode }) {
  return <div className={`ent-alert ${kind === "ok" ? "ent-alert-ok" : "ent-alert-info"}`} role="status">{children}</div>;
}

export function StatusBadge({ status }: { status: string }) {
  const { t } = useSession();
  const key = `st_${status}`;
  const label = t(key);
  return <span className={`badge ent-status ent-status-${status}`}>{label === key ? status : label}</span>;
}

/** Delegates to the design-system PageHeader (same props as before: title + optional action children). */
export function PageHeader({ title, description, children }: { title: string; description?: string; children?: React.ReactNode }) {
  return <DsPageHeader title={title} description={description}>{children}</DsPageHeader>;
}

export function PagerFooter({ count, next, loading, onMore }: { count: number; next: string | null; loading: boolean; onMore: () => void }) {
  const { t } = useSession();
  return (
    <div className="pagination-bar">
      <span className="muted" role="status">{t("loaded", { n: count })}{!next && count > 0 ? ` · ${t("endOfList")}` : ""}</span>
      {next && <button type="button" className="button-secondary" onClick={onMore} disabled={loading}>{loading ? t("loading") : t("loadMore")}</button>}
    </div>
  );
}

/** Renders children only if the role has `permission`; otherwise an explanatory message (backend still enforces). */
export function RequirePermission({ permission, children }: { permission: string; children: React.ReactNode }) {
  const { can, t, permStatus, reloadPermissions } = useSession();
  if (permStatus === "loading") return <div className="ent-alert ent-alert-info" role="status">{t("permLoading")}</div>;
  if (permStatus === "error") return <div className="ent-alert ent-alert-error" role="alert"><strong>{t("permErrorTitle")}</strong> {t("permErrorBody")} <button type="button" className="button-secondary" onClick={reloadPermissions}>{t("retry")}</button></div>;
  if (!can(permission)) return <div className="ent-alert ent-alert-info" role="note">{t("noPermission")} (<code>{permission}</code>)</div>;
  return <>{children}</>;
}

export function Table({ caption, children }: { caption: string; children: React.ReactNode }) {
  return <div className="ent-tablewrap" tabIndex={0} role="region" aria-label={caption}><table><caption className="ent-sr">{caption}</caption>{children}</table></div>;
}
