"use client";
import { useTheme } from "../theme/use-theme";
import type { ThemePreference } from "../theme/theme";
import { SegmentedControl } from "./SegmentedControl";

export type ThemeToggleLabels = Record<ThemePreference, string> & { group: string };

/** System / light / dark. Self-contained: it stores and applies the choice. Labels come from the caller's dictionary. */
export function ThemeToggle({ labels, dir, iconOnly = true }: { labels: ThemeToggleLabels; dir: "rtl" | "ltr"; iconOnly?: boolean }) {
  const { preference, setPreference } = useTheme();
  return (
    <SegmentedControl<ThemePreference> label={labels.group} dir={dir} value={preference} onChange={setPreference}
      options={[
        { value: "system", label: labels.system, icon: "monitor", iconOnly },
        { value: "light", label: labels.light, icon: "sun", iconOnly },
        { value: "dark", label: labels.dark, icon: "moon", iconOnly },
      ]} />
  );
}
