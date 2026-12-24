"use client";
import { useEffect, useRef } from "react";
import { railItems, stageLabelKey, stageStatusKey } from "../../_lib/engineering-logic";
import type { Journey } from "../../_lib/engineering-logic";
import { useSession } from "../../_lib/session";
import { clockTime, dayKey } from "../../_lib/time";

/** The backend's `journey.stages`, verbatim: this component only draws it. Scrolls the current stage into view on narrow screens. */
export function StageRail({ journey }: { journey: Journey }) {
  const { t } = useSession();
  const items = railItems(journey);
  const cur = useRef<HTMLLIElement | null>(null);
  const currentKey = items.find((s) => s.status === "current")?.key ?? "";
  useEffect(() => {
    const el = cur.current;
    if (el && typeof el.scrollIntoView === "function") el.scrollIntoView({ block: "nearest", inline: "center" });
  }, [currentKey]);
  if (items.length === 0) return null;
  return (
    <div className="eng-rail-wrap" tabIndex={0} role="region" aria-label={t("ENG_railLabel")}>
      <ol className="eng-rail">
        {items.map((s) => {
          const status = String(s.status);
          return (
            <li key={s.key} ref={status === "current" ? cur : undefined} className={`eng-rail-item eng-rail-item--${["done", "current", "pending", "failed", "skipped"].includes(status) ? status : "pending"}`}
              aria-current={status === "current" ? "step" : undefined}>
              <span className="eng-rail-dot" aria-hidden="true">{status === "done" ? "\u2713" : status === "failed" ? "!" : ""}</span>
              <span className="eng-rail-label">{t(stageLabelKey(s.key))}</span>
              <span className="eng-rail-state">{t(stageStatusKey(status))}</span>
              {s.at && <bdi className="eng-rail-at" dir="ltr" title={`${dayKey(s.at)} ${clockTime(s.at)}`}>{clockTime(s.at)}</bdi>}
            </li>
          );
        })}
      </ol>
    </div>
  );
}
