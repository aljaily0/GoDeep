import type { ReactNode } from "react";

export interface Column<T> { key: string; header: string; cell: (row: T) => ReactNode; numeric?: boolean }

/** Basic accessible table: caption (visually hidden), scoped headers, keyboard-scrollable region, logical alignment. */
export function DataTable<T>({ caption, columns, rows, rowKey }: { caption: string; columns: Column<T>[]; rows: T[]; rowKey: (row: T) => string | number }) {
  return (
    <div className="au-table-wrap" role="region" aria-label={caption} tabIndex={0}>
      <table className="au-table">
        <caption className="au-sr-only">{caption}</caption>
        <thead><tr>{columns.map((c) => <th key={c.key} scope="col">{c.header}</th>)}</tr></thead>
        <tbody>
          {rows.map((r) => <tr key={rowKey(r)}>{columns.map((c) => <td key={c.key} className={c.numeric ? "au-num" : undefined}>{c.cell(r)}</td>)}</tr>)}
        </tbody>
      </table>
    </div>
  );
}
