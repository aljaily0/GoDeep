import type { Tone } from "./Badge";
import { Icon } from "./Icon";
import type { IconName } from "./Icon";
import { TONE_ICON } from "./ui-logic";

/** Status as icon + text + colour. The text is required; the icon is decorative. */
export function StatusPill({ tone = "neutral", label, icon, title }: { tone?: Tone; label: string; icon?: IconName; title?: string }) {
  return (
    <span className={`au-pill au-pill--${tone}`} title={title}>
      <Icon name={icon ?? TONE_ICON[tone]} size={12} />
      {label}
    </span>
  );
}
