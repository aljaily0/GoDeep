"use client";
import { useMemo, useState } from "react";
import { Badge } from "../../../_design-system/components/Badge";
import { Button } from "../../../_design-system/components/Button";
import { Icon } from "../../../_design-system/components/Icon";
import { DIFF_INITIAL_LINES, DIFF_STEP_LINES, changeKey, changeTone, diffFileMismatch, diffTotals, fileLineCount, parseUnifiedDiff, visibleHunks } from "../../_lib/engineering-logic";
import type { ChangedFile, DiffFile } from "../../_lib/engineering-logic";
import { useSession } from "../../_lib/session";

const OPEN_ALL_UNDER = 600;

function FileDiff({ file, open, onToggle }: { file: DiffFile; open: boolean; onToggle: () => void }) {
  const { t } = useSession();
  const [limit, setLimit] = useState(DIFF_INITIAL_LINES);
  const v = useMemo(() => visibleHunks(file, limit), [file, limit]);
  const bodyId = `diff-${file.path.replace(/[^A-Za-z0-9_-]/g, "_")}`;
  return (
    <div className="eng-diff-file">
      <button type="button" className="eng-diff-head" aria-expanded={open} aria-controls={bodyId} onClick={onToggle}>
        <Icon name={open ? "check" : "list"} size={14} />
        <span className="eng-path">{file.path}</span>
        <Badge tone={changeTone(file.change)}>{t(changeKey(file.change))}</Badge>
        <span className="eng-stat eng-stat--add">+{file.additions}</span>
        <span className="eng-stat eng-stat--del">-{file.deletions}</span>
      </button>
      {open && (
        <div id={bodyId}>
          {file.malformed && <p className="eng-banner eng-banner--warn" role="note">{t("ENG_ch_malformed")}</p>}
          {file.binary && <p className="eng-muted" style={{ padding: "8px 12px" }}>{t("ENG_ch_binary")}</p>}
          {!file.binary && file.hunks.length === 0 && !file.malformed && <p className="eng-muted" style={{ padding: "8px 12px" }}>{t("ENG_ch_noHunks")}</p>}
          {file.hunks.length > 0 && (
            <div className="eng-diff-scroll" tabIndex={0} role="region" aria-label={file.path} dir="ltr">
              <div className="eng-diff-body">
                {v.hunks.map((h, hi) => (
                  <div key={hi}>
                    <div className="eng-hunk">{h.header}</div>
                    {h.lines.map((l, li) => (
                      <div key={li} className={`eng-dl eng-dl--${l.kind}`}>
                        <span className="eng-ln" aria-hidden="true">{l.oldNo ?? ""}</span>
                        <span className="eng-ln" aria-hidden="true">{l.newNo ?? ""}</span>
                        <span className="eng-sign">{l.kind === "add" ? "+" : l.kind === "del" ? "-" : l.kind === "note" ? "\\" : " "}</span>
                        <span className="eng-code">{l.text}</span>
                      </div>
                    ))}
                  </div>
                ))}
              </div>
            </div>
          )}
          {v.hidden > 0 && (
            <div className="eng-diff-more">
              <span role="status">{t("ENG_ch_hidden", { n: v.hidden })}</span>
              <Button size="sm" onClick={() => setLimit((n) => n + DIFF_STEP_LINES)}>{t("ENG_ch_showMore", { n: Math.min(DIFF_STEP_LINES, v.hidden) })}</Button>
              <Button size="sm" variant="ghost" onClick={() => setLimit(Number.MAX_SAFE_INTEGER)}>{t("ENG_ch_showAll")}</Button>
            </div>
          )}
          {limit > DIFF_INITIAL_LINES && v.hidden === 0 && fileLineCount(file) > DIFF_INITIAL_LINES && (
            <div className="eng-diff-more"><Button size="sm" variant="ghost" onClick={() => setLimit(DIFF_INITIAL_LINES)}>{t("ENG_ch_collapse")}</Button></div>
          )}
        </div>
      )}
    </div>
  );
}

/** Hand-written unified diff viewer: always LTR and monospace, line numbers, added/removed colouring, per-file truncation. */
export function DiffViewer({ diff, listed }: { diff: string; listed: ChangedFile[] }) {
  const { t } = useSession();
  const parsed = useMemo(() => parseUnifiedDiff(diff), [diff]);
  const totals = diffTotals(parsed.files);
  const total = useMemo(() => parsed.files.reduce((a, f) => a + fileLineCount(f), 0), [parsed]);
  const [closed, setClosed] = useState<Record<string, boolean>>({});
  const mismatch = useMemo(() => diffFileMismatch(listed, parsed.files), [listed, parsed]);
  const isOpen = (f: DiffFile, i: number) => closed[f.path] === undefined ? total <= OPEN_ALL_UNDER || i === 0 : !closed[f.path];
  if (!diff.trim()) return <p className="eng-muted">{t("ENG_ch_noDiff")}</p>;
  const mism = [...mismatch.missingInDiff, ...mismatch.extraInDiff];
  return (
    <div className="au-stack" aria-label={t("ENG_ch_diff")}>
      <div className="eng-row">
        <strong>{t("ENG_ch_diff")}</strong>
        <span className="eng-muted">{t("ENG_ch_summary", { f: totals.files, a: totals.additions, d: totals.deletions })}</span>
      </div>
      {parsed.truncatedInput && <p className="eng-banner eng-banner--warn" role="note">{t("ENG_ch_truncatedInput")}</p>}
      {mism.length > 0 && <p className="eng-banner eng-banner--warn" role="note">{t("ENG_ch_mismatch", { p: mism.slice(0, 5).join(", ") })}</p>}
      {parsed.files.map((f, i) => {
        const open = isOpen(f, i);
        return <FileDiff key={`${f.path}-${i}`} file={f} open={open} onToggle={() => setClosed((s) => ({ ...s, [f.path]: open }))} />;
      })}
    </div>
  );
}
