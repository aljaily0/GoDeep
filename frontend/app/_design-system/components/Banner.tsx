import type { ReactNode } from "react";
import type { Tone } from "./Badge";
import { Icon } from "./Icon";
import { TONE_ICON } from "./ui-logic";

export interface BannerProps {
  tone?: Exclude<Tone, "accent">;
  title?: string;
  children?: ReactNode;
  actions?: ReactNode;
  /** Announce when it appears because of a user action or new data; leave off for static page content. */
  live?: boolean;
}

/** Inline callout. The tone is carried by icon shape and wording as well as colour. */
export function Banner({ tone = "info", title, children, actions, live }: BannerProps) {
  return (
    <div className={`au-banner au-banner--${tone}`} role={live ? (tone === "error" ? "alert" : "status") : undefined}>
      <Icon name={tone === "neutral" ? "info" : tone === "error" ? "alert" : TONE_ICON[tone]} />
      <div className="au-banner-body">
        {title && <strong>{title}</strong>}
        {children && <div className="au-banner-text">{children}</div>}
      </div>
      {actions && <div className="au-banner-actions">{actions}</div>}
    </div>
  );
}
