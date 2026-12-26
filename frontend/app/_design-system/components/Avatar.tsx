import { initials } from "./ui-logic";

/** Initials avatar (no remote images). Use `decorative` when the name is written next to it. */
export function Avatar({ name, size = "md", decorative }: { name: string; size?: "sm" | "md" | "lg"; decorative?: boolean }) {
  return (
    <span className={`au-avatar au-avatar--${size}`} role={decorative ? undefined : "img"} aria-label={decorative ? undefined : name}
      aria-hidden={decorative || undefined} title={name}>
      <span aria-hidden="true">{initials(name)}</span>
    </span>
  );
}
