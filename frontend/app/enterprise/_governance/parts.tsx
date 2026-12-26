"use client";
import { useEffect, useRef } from "react";
import type { ReactNode } from "react";
import { Card } from "../../_design-system/components/Card";
import { Icon } from "../../_design-system/components/Icon";
import type { IconName } from "../../_design-system/components/Icon";
import { StatusPill } from "../../_design-system/components/StatusPill";
import type { Tone } from "../../_design-system/components/Badge";
import { useSession } from "../_lib/session";

/** Headline figures or states of a governance surface. Values are real data or an explicit "unknown". */
export function PostureStrip({ label, items }: { label: string; items: { id: string; label: string; icon: IconName; value: ReactNode }[] }) {
  return (
    <ul className="gv-strip" aria-label={label}>
      {items.map((i) => (
        <li key={i.id}>
          <Card padding="sm" className="gv-stat">
            <span className="gv-stat-label"><Icon name={i.icon} size={16} />{i.label}</span>
            <span className="gv-stat-value">{i.value}</span>
          </Card>
        </li>
      ))}
    </ul>
  );
}

export interface Right { id: string; permission: string; allowed: boolean }
/** "Why can't I": each governed action with the permission it needs and whether the current role holds it. */
export function RightsPanel({ rights, role }: { rights: Right[]; role: string }) {
  const { t } = useSession();
  return (
    <Card as="section" aria-labelledby="gv-rights-h" className="gv-rights">
      <h2 id="gv-rights-h" className="gv-h">{t("GV_rights_title")}</h2>
      <p className="au-note">{t("GV_rights_role", { role })}</p>
      <ul>
        {rights.map((r) => (
          <li key={r.id}>
            <span>{t(`GV_right_${r.id}`)}<small>{t("GV_needs")}: <bdi dir="ltr"><code>{r.permission}</code></bdi></small></span>
            <StatusPill tone={r.allowed ? "success" : "neutral"} icon={r.allowed ? "check" : "lock"} label={t(r.allowed ? "GV_allowed" : "GV_notAllowed")} />
          </li>
        ))}
      </ul>
      {rights.some((r) => !r.allowed) && <p className="au-note">{t("GV_rights_how")}</p>}
    </Card>
  );
}

/** The reason a control is not offered, written next to where it would be. */
export function Why({ children }: { children: ReactNode }) {
  return <span className="gv-why"><Icon name="lock" size={14} />{children}</span>;
}

export function Pill({ tone, label }: { tone: Tone; label: string }) {
  return <StatusPill tone={tone} label={label} />;
}

/** Moves focus to an alert that appeared because of the user's action. */
export function FocusOnMount({ children }: { children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => { ref.current?.focus(); }, []);
  return <div ref={ref} tabIndex={-1}>{children}</div>;
}

/** After a rejected submit: focus the first invalid control, or the error summary when the error has no single control. */
export function focusFirstInvalid(form: HTMLFormElement | null) {
  requestAnimationFrame(() => {
    const el = form?.querySelector<HTMLElement>('[aria-invalid="true"]') ?? form?.querySelector<HTMLElement>("[data-error-summary]");
    el?.focus();
  });
}
