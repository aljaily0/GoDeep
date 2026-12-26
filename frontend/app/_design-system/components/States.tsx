import type { ReactNode } from "react";
import { Button } from "./Button";
import { Icon } from "./Icon";
import type { IconName } from "./Icon";

interface StateBase { title?: string; children?: ReactNode; action?: ReactNode }
function Box({ kind, icon, title, children, action, role }: StateBase & { kind: string; icon: IconName; role?: "status" | "alert" }) {
  return (
    <div className={`au-state au-state--${kind}`} role={role}>
      <span className="au-state-icon"><Icon name={icon} size={22} /></span>
      {title && <strong>{title}</strong>}
      {children && <p>{children}</p>}
      {action}
    </div>
  );
}

export function EmptyState({ title, children, action, icon = "inbox" }: StateBase & { icon?: IconName }) {
  return <Box kind="empty" icon={icon} title={title} action={action}>{children}</Box>;
}

export function LoadingState({ label }: { label: string }) {
  return <div className="au-state" role="status" aria-live="polite"><span className="au-spinner" aria-hidden="true" /><span>{label}</span></div>;
}

export interface ErrorStateProps extends StateBase {
  /** e.g. correlation id / error code lines shown as small meta text. */
  meta?: string[];
  onRetry?: () => void;
  retryLabel?: string;
}
export function ErrorState({ title, children, meta, onRetry, retryLabel }: ErrorStateProps) {
  return (
    <Box kind="error" icon="alert" role="alert" title={title}
      action={<>{meta?.map((m, i) => <span key={i} className="au-state-meta">{m}</span>)}
        {onRetry && <Button size="sm" onClick={onRetry} icon={<Icon name="refresh" size={14} />}>{retryLabel}</Button>}</>}>
      {children}
    </Box>
  );
}

/** "No backend source": the honest state for capabilities that have no endpoint. Never show numbers here. */
export function UnavailableState({ title, children, badge, reason }: StateBase & { badge?: ReactNode; /** Why it is not available (e.g. "no endpoint yet"). */ reason?: ReactNode }) {
  return <Box kind="unavailable" icon="info" role="status" title={title} action={<>{reason && <span className="au-state-meta">{reason}</span>}{badge}</>}>{children}</Box>;
}
