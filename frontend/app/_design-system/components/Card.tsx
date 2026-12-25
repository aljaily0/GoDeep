import type { HTMLAttributes, ReactNode } from "react";

export interface CardProps extends HTMLAttributes<HTMLElement> {
  as?: "div" | "section" | "article" | "li";
  /** 0 = outlined only, 1 = resting panel, 2 = raised above its neighbours. */
  elevation?: 0 | 1 | 2;
  padding?: "none" | "sm" | "md" | "lg";
  children: ReactNode;
}

/** Surface container. Give a `section`/`article` card an `aria-labelledby` pointing at its heading. */
export function Card({ as: Tag = "div", elevation = 1, padding = "md", className, children, ...rest }: CardProps) {
  return <Tag className={["au-card", `au-card--e${elevation}`, `au-card--p-${padding}`, className ?? ""].filter(Boolean).join(" ")} {...rest}>{children}</Tag>;
}
