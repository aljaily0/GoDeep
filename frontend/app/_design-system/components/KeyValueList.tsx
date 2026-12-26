import type { ReactNode } from "react";

export interface KeyValueItem { id: string; label: string; value: ReactNode; mono?: boolean }

/** Definition list for record details. A missing value is stated (`emptyLabel`), never filled in. */
export function KeyValueList({ items, emptyLabel }: { items: KeyValueItem[]; emptyLabel: string }) {
  return (
    <dl className="au-kv">
      {items.map((i) => (
        <div key={i.id} className="au-kv-row">
          <dt>{i.label}</dt>
          <dd className={i.mono ? "au-mono" : undefined}>
            {i.value === null || i.value === undefined || i.value === "" ? <span className="au-kv-empty">{emptyLabel}</span> : <bdi>{i.value}</bdi>}
          </dd>
        </div>
      ))}
    </dl>
  );
}
