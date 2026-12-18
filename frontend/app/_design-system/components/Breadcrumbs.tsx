import Link from "next/link";
import { Icon } from "./Icon";

export interface Crumb { label: string; href?: string }

/** The last crumb is the current page (aria-current). Separators are decorative and mirror in RTL. */
export function Breadcrumbs({ items, label }: { items: Crumb[]; label: string }) {
  return (
    <nav className="au-crumbs" aria-label={label}>
      <ol>
        {items.map((c, i) => {
          const last = i === items.length - 1;
          return (
            <li key={`${i}-${c.label}`}>
              {last || !c.href ? <span aria-current={last ? "page" : undefined}>{c.label}</span> : <Link href={c.href}>{c.label}</Link>}
              {!last && <span className="au-crumb-sep" aria-hidden="true"><Icon name="chevronRight" size={14} className="au-mirror" /></span>}
            </li>
          );
        })}
      </ol>
    </nav>
  );
}
