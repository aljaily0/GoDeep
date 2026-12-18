import type { ReactNode } from "react";

export function PageHeader({ title, description, children, id }: { title: string; description?: string; children?: ReactNode; id?: string }) {
  return (
    <div className="au-pagehead">
      <div><h1 id={id}>{title}</h1>{description && <p className="au-pagehead-desc">{description}</p>}</div>
      {children && <div className="au-pagehead-actions">{children}</div>}
    </div>
  );
}

export function SectionHeader({ title, description, children, id }: { title: string; description?: string; children?: ReactNode; id?: string }) {
  return (
    <div className="au-sectionhead">
      <div><h2 id={id}>{title}</h2>{description && <p>{description}</p>}</div>
      {children}
    </div>
  );
}
