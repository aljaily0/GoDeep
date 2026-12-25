"use client";
import { SegmentedControl } from "./SegmentedControl";

export type UiLanguage = "ar" | "en";

/** Presentation only: the caller owns the language state and persistence. Each option is written in its own language. */
export function LanguageToggle({ value, onChange, label }: { value: UiLanguage; onChange: (lang: UiLanguage) => void; label: string }) {
  return (
    <SegmentedControl<UiLanguage> label={label} dir={value === "ar" ? "rtl" : "ltr"} value={value} onChange={onChange}
      options={[{ value: "ar", label: "\u0627\u0644\u0639\u0631\u0628\u064A\u0629", lang: "ar" }, { value: "en", label: "English", lang: "en" }]} />
  );
}
