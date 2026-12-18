import { forwardRef } from "react";
import type { ButtonHTMLAttributes, ReactNode } from "react";

export type ButtonVariant = "primary" | "secondary" | "ghost" | "danger";
export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  size?: "md" | "sm";
  /** Shows a spinner, sets aria-busy and blocks activation (focus is kept). */
  loading?: boolean;
  /** Optional leading icon (decorative). */
  icon?: ReactNode;
}

export function buttonClass(variant: ButtonVariant = "secondary", size: "md" | "sm" = "md", extra?: string) {
  return ["au-btn", `au-btn--${variant}`, size === "sm" ? "au-btn--sm" : "", extra ?? ""].filter(Boolean).join(" ");
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  { variant = "secondary", size = "md", loading = false, icon, className, children, disabled, type = "button", onClick, ...rest }, ref) {
  return (
    <button ref={ref} type={type} className={buttonClass(variant, size, className)} disabled={disabled}
      aria-busy={loading || undefined} aria-disabled={loading || undefined}
      onClick={loading ? (e) => e.preventDefault() : onClick} {...rest}>
      {loading ? <span className="au-spinner" aria-hidden="true" /> : icon}
      {children}
    </button>
  );
});

export interface IconButtonProps extends Omit<ButtonHTMLAttributes<HTMLButtonElement>, "aria-label"> {
  /** Required: icon-only controls need an accessible name. */
  label: string;
  outline?: boolean;
}
export const IconButton = forwardRef<HTMLButtonElement, IconButtonProps>(function IconButton(
  { label, outline, className, children, type = "button", ...rest }, ref) {
  return (
    <button ref={ref} type={type} aria-label={label} title={label}
      className={["au-icon-btn", outline ? "au-icon-btn--outline" : "", className ?? ""].filter(Boolean).join(" ")} {...rest}>
      {children}
    </button>
  );
});
