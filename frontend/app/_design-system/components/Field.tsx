import { forwardRef, useId } from "react";
import type { InputHTMLAttributes } from "react";
import { Icon } from "./Icon";

export interface InputProps extends InputHTMLAttributes<HTMLInputElement> {
  label: string;
  hint?: string;
  error?: string;
}
/** Labelled text input. Label is always rendered (visible); hint/error are linked with aria-describedby. */
export const Input = forwardRef<HTMLInputElement, InputProps>(function Input({ label, hint, error, id, className, ...rest }, ref) {
  const auto = useId(); const fid = id ?? auto;
  const desc = [hint ? `${fid}-hint` : "", error ? `${fid}-err` : ""].filter(Boolean).join(" ") || undefined;
  return (
    <div className="au-field">
      <label htmlFor={fid}>{label}</label>
      <input ref={ref} id={fid} className={["au-input", className ?? ""].join(" ").trim()} aria-invalid={error ? true : undefined} aria-describedby={desc} {...rest} />
      {hint && <span id={`${fid}-hint`} className="au-field-hint">{hint}</span>}
      {error && <span id={`${fid}-err`} className="au-field-error" role="alert">{error}</span>}
    </div>
  );
});

export interface SearchInputProps extends Omit<InputHTMLAttributes<HTMLInputElement>, "type"> { label: string }
/** Search field; the label is visually hidden but present for assistive tech. */
export const SearchInput = forwardRef<HTMLInputElement, SearchInputProps>(function SearchInput({ label, id, className, ...rest }, ref) {
  const auto = useId(); const fid = id ?? auto;
  return (
    <div className="au-search">
      <label htmlFor={fid} className="au-sr-only">{label}</label>
      <Icon name="search" />
      <input ref={ref} id={fid} type="search" className={["au-input", className ?? ""].join(" ").trim()} placeholder={label} {...rest} />
    </div>
  );
});
