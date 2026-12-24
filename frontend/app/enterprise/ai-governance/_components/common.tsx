"use client";
import type { ReactNode } from "react";
import { Badge } from "../../../_design-system/components/Badge";
import type { Tone } from "../../_lib/ai-governance-logic";
import { reasonLabel } from "../../_lib/ai-governance-logic";
import { Ltr } from "../../_lib/centre-ui";
import { useSession } from "../../_lib/session";

export function ToneBadge({ tone, children, title }: { tone: Tone; children: ReactNode; title?: string }) {
  return <Badge tone={tone} title={title}>{children}</Badge>;
}

/** Reason / detection codes as chips: translated when the code is a known stable one, otherwise the raw code (LTR). */
export function CodeChips({ codes }: { codes: string[] | null | undefined }) {
  const { t } = useSession();
  if (!codes || codes.length === 0) return <span className="au-note">{"\u2014"}</span>;
  return (
    <span className="aig-reasons">
      {codes.map((c, i) => {
        const l = reasonLabel(t, c);
        return <span key={`${c}-${i}`} className="au-chip-static" title={c}>{l === c ? <Ltr>{c}</Ltr> : l}</span>;
      })}
    </span>
  );
}

export function Kv({ rows }: { rows: { label: string; value: ReactNode }[] }) {
  return <dl className="au-kv">{rows.map((r, i) => <div key={i} style={{ display: "contents" }}><dt>{r.label}</dt><dd>{r.value}</dd></div>)}</dl>;
}

export function ServerErrors({ map, field }: { map: Record<string, string[]>; field: string }) {
  const m = map[field];
  if (!m || m.length === 0) return null;
  return <span className="au-field-error" role="alert">{m.join(" \u00b7 ")}</span>;
}
