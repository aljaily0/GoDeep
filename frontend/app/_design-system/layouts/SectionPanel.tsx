import type { ReactNode } from "react";
import { SectionHeader } from "../components/Header";

/** A titled panel; `aria-labelledby` ties the region to its heading. */
export function SectionPanel({ id, title, description, actions, children }: { id: string; title: string; description?: string; actions?: ReactNode; children: ReactNode }) {
  return (
    <section className="au-panel" aria-labelledby={id}>
      <SectionHeader id={id} title={title} description={description}>{actions}</SectionHeader>
      {children}
    </section>
  );
}
