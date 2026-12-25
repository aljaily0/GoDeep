/**
 * Pure logic of the Engineering Task Journey workspace (contract: docs/01-architecture/ai-architecture/ENGINEERING_EXECUTION.md).
 * The backend is the only authority on stage and actions: this module maps what it returns to display metadata, request
 * descriptors, a unified-diff model, a merged timeline and polling decisions. It never derives a stage or an action.
 */
import { clockTime, dayKey } from "./time";
import type { JourneyStep, StepState } from "../_journey/model";

// ------------------------------------------------------------------------------------------------------ types (contract section 5)
export const STAGES = [
  "request_created", "analyzing", "context_collection", "planning", "plan_validation", "awaiting_approval", "approved",
  "execution_queued", "executing", "build_and_test", "independent_verification", "awaiting_review", "completed", "rejected",
  "failed", "cancelled",
] as const;
export type StageKey = (typeof STAGES)[number];
export type StageStatus = "done" | "current" | "pending" | "failed" | "skipped";
export type Tone = "neutral" | "success" | "warning" | "error" | "info";

export interface JourneyStageEntry { key: string; status: StageStatus | string; at: string | null }
export interface RepoRef { id: number; name: string }
export interface JourneySummary {
  task_id: number; title: string; stage: string; journey_state: string; repository: RepoRef | null; updated_at: string | null;
  plan_version: number | null; latest_execution_id: string | number | null;
}
export interface ExecutionObj {
  execution_id: string | number; task_id: number; status: string; stage: string; error: string | null;
  agent?: { id: string; version: string } | null; verifier?: { principal: string } | null;
  profile?: { id: string; image: string } | null;
  sandbox?: { runtime: string; network: string; cpus: number | string; memory: number | string; pids: number; timeout_seconds: number } | null;
  started_at: string | null; completed_at: string | null; elapsed_seconds: number | null;
  model?: { provider: string; model: string; prompt_version: string } | null;
  usage?: { tokens: number; cost: number | string } | null;
  plan_version: number | null; plan_digest: string | null; base_commit: string | null; result_tree: string | null; warnings: unknown[];
}
export interface Journey extends JourneySummary {
  request: { text: string; requested_by: number | null; created_at: string | null } | null;
  stages: JourneyStageEntry[];
  analysis: { execution_id: string | number; status: string; workflow_stage: string | null; error: string | null } | null;
  interpretation: Record<string, unknown> | null;
  plan: { version: number; status: string; digest: string; validation: { valid: boolean; issues: ValidationIssue[] } | null;
    approval: { id: string; status: string; decided_by: number | null; decided_at: string | null } | null } | null;
  execution_request: { artifact_id: string | number; plan_version: number; status: string } | null;
  execution: ExecutionObj | null;
  review: { decision: "accepted" | "rejected"; by: number | null; at: string | null; comment: string | null } | null;
  available_actions: string[];
  stale_after_seconds: number;
}
export interface ValidationIssue { code?: string; path?: string; message?: string; severity?: string }
export interface ChangedFile { path: string; change: string; additions: number; deletions: number; plan_step_ids: string[] }
export interface ChangesDoc {
  base_commit: string | null; branch: string | null; result_tree: string | null; diff_sha256: string; files: ChangedFile[]; diff: string;
}
export interface TaskEvent {
  seq: number; event_type?: string; operation: string; from_state?: string | null; to_state?: string | null;
  actor_user_id?: number | null; actor_kind?: string | null; reason?: string | null; details?: Record<string, unknown> | null;
  occurred_at: string | null;
}

// ------------------------------------------------------------------------------------------------------ stage metadata
export type StageGroup = "intake" | "planning" | "execution" | "review" | "final";
export interface StageMeta { tone: Tone; terminal: boolean; group: StageGroup; icon: "clock" | "search" | "list" | "lock" | "check" | "cpu" | "shield" | "alert" | "close" | "verify" }

export const STAGE_META: Record<StageKey, StageMeta> = {
  request_created: { tone: "info", terminal: false, group: "intake", icon: "clock" },
  analyzing: { tone: "info", terminal: false, group: "intake", icon: "search" },
  context_collection: { tone: "info", terminal: false, group: "intake", icon: "search" },
  planning: { tone: "info", terminal: false, group: "planning", icon: "list" },
  plan_validation: { tone: "info", terminal: false, group: "planning", icon: "verify" },
  awaiting_approval: { tone: "warning", terminal: false, group: "planning", icon: "lock" },
  approved: { tone: "success", terminal: false, group: "planning", icon: "check" },
  execution_queued: { tone: "info", terminal: false, group: "execution", icon: "clock" },
  executing: { tone: "info", terminal: false, group: "execution", icon: "cpu" },
  build_and_test: { tone: "info", terminal: false, group: "execution", icon: "cpu" },
  independent_verification: { tone: "info", terminal: false, group: "execution", icon: "shield" },
  awaiting_review: { tone: "warning", terminal: false, group: "review", icon: "lock" },
  completed: { tone: "success", terminal: true, group: "final", icon: "check" },
  rejected: { tone: "error", terminal: true, group: "final", icon: "close" },
  failed: { tone: "error", terminal: true, group: "final", icon: "alert" },
  cancelled: { tone: "neutral", terminal: true, group: "final", icon: "close" },
};
const UNKNOWN_STAGE: StageMeta = { tone: "neutral", terminal: false, group: "intake", icon: "clock" };

export function isKnownStage(stage: string | null | undefined): stage is StageKey {
  return !!stage && Object.prototype.hasOwnProperty.call(STAGE_META, stage);
}
export function stageMeta(stage: string | null | undefined): StageMeta {
  return isKnownStage(stage) ? STAGE_META[stage] : UNKNOWN_STAGE;
}
export function stageLabelKey(stage: string | null | undefined): string {
  return isKnownStage(stage) ? `ENG_stage_${stage}` : "ENG_stage_unknown";
}
export function stageHintKey(stage: string | null | undefined): string {
  return isKnownStage(stage) ? `ENG_stagehint_${stage}` : "ENG_stagehint_unknown";
}
/** Terminal stages stop polling. An unknown stage is NOT terminal (keep watching rather than freeze on a new backend value). */
export function isTerminalStage(stage: string | null | undefined): boolean {
  return isKnownStage(stage) ? STAGE_META[stage].terminal : false;
}
export function stageOrder(stage: string): number {
  return (STAGES as readonly string[]).indexOf(stage);
}
export function stageStatusTone(status: string): Tone {
  switch (status) {
    case "done": return "success";
    case "current": return "info";
    case "failed": return "error";
    default: return "neutral";
  }
}
export function stageStatusKey(status: string): string {
  return ["done", "current", "pending", "failed", "skipped"].includes(status) ? `ENG_rail_${status}` : "ENG_rail_pending";
}
/** The rail is exactly `journey.stages` as the backend sent it (order and statuses untouched). */
export function railItems(j: Pick<Journey, "stages"> | null): JourneyStageEntry[] {
  return j && Array.isArray(j.stages) ? j.stages : [];
}

// ------------------------------------------------------------------------------------------------------ list filters
export const STAGE_FILTER_OPTIONS: readonly StageKey[] = STAGES;
export interface ListQuery { limit: number; cursor: string | null; stage: string }
export function listQuery(stage: string, cursor: string | null, limit = 25): Record<string, string | number> {
  const q: Record<string, string | number> = { limit };
  if (cursor) q.cursor = cursor;
  if (isKnownStage(stage)) q.stage = stage;
  return q;
}

// ------------------------------------------------------------------------------------------------------ new request form
export const REQUEST_LIMITS = { titleMin: 2, titleMax: 240, textMin: 10, textMax: 8000 } as const;
export type RequestError = "title" | "text" | "repository";
export function validateNewRequest(f: { repositoryId: string; title: string; text: string }): RequestError[] {
  const errs: RequestError[] = [];
  const t = f.title.trim(), x = f.text.trim();
  if (t.length < REQUEST_LIMITS.titleMin || t.length > REQUEST_LIMITS.titleMax) errs.push("title");
  if (x.length < REQUEST_LIMITS.textMin || x.length > REQUEST_LIMITS.textMax) errs.push("text");
  if (!/^\d+$/.test(f.repositoryId)) errs.push("repository");
  return errs;
}
export function newRequestBody(f: { repositoryId: string; title: string; text: string }) {
  return { repository_id: Number(f.repositoryId), title: f.title.trim(), request: f.text.trim() };
}
export interface RepositoryLite { id: number; name: string; status?: string; classification?: string }
export function selectableRepositories(items: RepositoryLite[]): RepositoryLite[] {
  return items.filter((r) => !r.status || r.status === "active");
}

// ------------------------------------------------------------------------------------------------------ actions
export const ACTIONS = [
  "approve_plan", "reject_plan", "request_changes", "create_execution_request", "start_execution", "cancel_execution",
  "accept_result", "reject_result", "reanalyze",
] as const;
export type ActionId = (typeof ACTIONS)[number];

export interface ActionSpec {
  id: ActionId;
  /** Permission the endpoint needs (contract section 5 and the Phase 3 routes); only used to disable the button, the backend decides. */
  permission: string;
  /** danger = rejects/cancels/aborts; primary = a recorded positive decision. */
  tone: "danger" | "primary";
  /** Free text the endpoint requires; null = confirmation only. */
  input: { field: "reason" | "feedback" | "comment"; min: number; max: number; required: boolean } | null;
  /** The action cannot be taken back. */
  irreversible: boolean;
}
export const ACTION_SPECS: Record<ActionId, ActionSpec> = {
  approve_plan: { id: "approve_plan", permission: "tasks.approve", tone: "primary", input: { field: "reason", min: 3, max: 1000, required: true }, irreversible: false },
  reject_plan: { id: "reject_plan", permission: "tasks.approve", tone: "danger", input: { field: "reason", min: 3, max: 2000, required: true }, irreversible: true },
  request_changes: { id: "request_changes", permission: "tasks.approve", tone: "primary", input: { field: "feedback", min: 1, max: 4000, required: true }, irreversible: false },
  create_execution_request: { id: "create_execution_request", permission: "tasks.update", tone: "primary", input: null, irreversible: false },
  start_execution: { id: "start_execution", permission: "tasks.update", tone: "primary", input: null, irreversible: false },
  cancel_execution: { id: "cancel_execution", permission: "tasks.update", tone: "danger", input: { field: "reason", min: 3, max: 2000, required: true }, irreversible: true },
  accept_result: { id: "accept_result", permission: "tasks.approve", tone: "primary", input: { field: "comment", min: 3, max: 2000, required: true }, irreversible: true },
  reject_result: { id: "reject_result", permission: "tasks.approve", tone: "danger", input: { field: "reason", min: 3, max: 2000, required: true }, irreversible: true },
  reanalyze: { id: "reanalyze", permission: "tasks.manage", tone: "primary", input: { field: "reason", min: 3, max: 2000, required: true }, irreversible: false },
};
export function isActionId(a: string): a is ActionId {
  return Object.prototype.hasOwnProperty.call(ACTION_SPECS, a);
}
/** Actions to render: exactly those the backend listed (unknown ids are dropped, order and duplicates normalised). */
export function visibleActions(j: Pick<Journey, "available_actions"> | null): ActionSpec[] {
  if (!j || !Array.isArray(j.available_actions)) return [];
  const seen = new Set<string>();
  const out: ActionSpec[] = [];
  for (const a of j.available_actions) {
    if (isActionId(a) && !seen.has(a)) { seen.add(a); out.push(ACTION_SPECS[a]); }
  }
  return out;
}

export interface ActionRequest { method: "POST"; path: string; body?: Record<string, unknown> }
export type ActionBuild = { ok: true; request: ActionRequest } | { ok: false; code: "input_required" | "input_too_short" | "input_too_long" | "missing_context" };

export function validateActionInput(id: ActionId, text: string): "ok" | "input_required" | "input_too_short" | "input_too_long" {
  const spec = ACTION_SPECS[id].input;
  if (!spec) return "ok";
  const v = text.trim();
  if (!v) return spec.required ? "input_required" : "ok";
  if (v.length < spec.min) return "input_too_short";
  if (v.length > spec.max) return "input_too_long";
  return "ok";
}

/**
 * Descriptor of the POST for an action. `path` is relative to /api/v1/organizations/{org}. `diffSha256` must come from
 * GET .../changes for accept_result (the digest the reviewer actually saw).
 */
export function buildActionRequest(id: ActionId, j: Journey, text: string, ctx: { diffSha256?: string | null } = {}): ActionBuild {
  const v = validateActionInput(id, text);
  if (v !== "ok") return { ok: false, code: v };
  const input = text.trim();
  const tid = j.task_id;
  const plan = j.plan;
  const exec = j.execution;
  switch (id) {
    case "approve_plan":
      if (!plan) return { ok: false, code: "missing_context" };
      return { ok: true, request: { method: "POST", path: `/engineering/tasks/${tid}/plans/${plan.version}/approve`, body: { plan_digest: plan.digest, reason: input } } };
    case "reject_plan":
      if (!plan) return { ok: false, code: "missing_context" };
      return { ok: true, request: { method: "POST", path: `/engineering/tasks/${tid}/plans/${plan.version}/reject`, body: { reason: input } } };
    case "request_changes":
      if (!plan) return { ok: false, code: "missing_context" };
      return { ok: true, request: { method: "POST", path: `/engineering/tasks/${tid}/plans/${plan.version}/request-changes`, body: { feedback: input } } };
    case "create_execution_request":
      if (!plan) return { ok: false, code: "missing_context" };
      return { ok: true, request: { method: "POST", path: `/engineering/tasks/${tid}/execution-requests`, body: { plan_version: plan.version, plan_digest: plan.digest } } };
    case "start_execution":
      return { ok: true, request: { method: "POST", path: `/engineering/tasks/${tid}/executions` } };
    case "cancel_execution":
      if (!exec) return { ok: false, code: "missing_context" };
      return { ok: true, request: { method: "POST", path: `/engineering/executions/${exec.execution_id}/cancel`, body: { reason: input } } };
    case "accept_result":
      if (!exec || !ctx.diffSha256) return { ok: false, code: "missing_context" };
      return { ok: true, request: { method: "POST", path: `/engineering/tasks/${tid}/result/accept`, body: { execution_id: exec.execution_id, diff_sha256: ctx.diffSha256, comment: input } } };
    case "reject_result":
      if (!exec) return { ok: false, code: "missing_context" };
      return { ok: true, request: { method: "POST", path: `/engineering/tasks/${tid}/result/reject`, body: { execution_id: exec.execution_id, reason: input } } };
    case "reanalyze":
      return { ok: true, request: { method: "POST", path: `/engineering/tasks/${tid}/reanalyze`, body: { reason: input } } };
  }
}
export function actionNeedsDiffDigest(id: ActionId): boolean {
  return id === "accept_result";
}

// ------------------------------------------------------------------------------------------------------ errors
export type ProblemClass = "unavailable" | "forbidden" | "empty" | "error";
const UNAVAILABLE_CODES = new Set(["engineering_executor_disabled", "engineering_agent_disabled", "kill_switch_active"]);
/**
 * 501/503 and the *_disabled codes are "unavailable" (never shown as success). 404 is "empty" only where the caller says
 * the resource simply does not exist yet (context/changes/checks/verification before they are produced).
 */
export function classifyProblem(status: number, code?: string | null, opts: { notFoundIsEmpty?: boolean } = {}): ProblemClass {
  if (status === 501 || status === 503 || (code && UNAVAILABLE_CODES.has(code))) return "unavailable";
  if (status === 403) return "forbidden";
  if (status === 404 && opts.notFoundIsEmpty) return "empty";
  return "error";
}

// ------------------------------------------------------------------------------------------------------ polling and staleness
export const DEFAULT_POLL_SECONDS = 5;
export const STALE_FACTOR = 3;
export function pollSeconds(j: Pick<Journey, "stale_after_seconds"> | null): number {
  const n = j ? Number(j.stale_after_seconds) : NaN;
  if (!Number.isFinite(n) || n <= 0) return DEFAULT_POLL_SECONDS;
  return Math.min(Math.max(Math.round(n), 2), 120);
}
export function shouldPoll(s: { stage: string | null | undefined; visible: boolean; loaded: boolean }): boolean {
  return s.loaded && s.visible && !isTerminalStage(s.stage);
}
/** Next delay: the interval, doubled per consecutive failure, capped at 60 s. */
export function nextPollDelayMs(intervalSeconds: number, failures: number): number {
  const base = intervalSeconds * 1000;
  return Math.min(base * Math.pow(2, Math.max(0, Math.min(failures, 6))), 60_000);
}
/** Stale when the last successful refresh is older than 3x the interval. A terminal journey is never stale (nothing to refresh). */
export function isStale(lastOkMs: number | null, nowMs: number, intervalSeconds: number, stage?: string | null): boolean {
  if (stage && isTerminalStage(stage)) return false;
  if (lastOkMs === null) return false;
  return nowMs - lastOkMs > STALE_FACTOR * intervalSeconds * 1000;
}

// ------------------------------------------------------------------------------------------------------ elapsed and short ids
export function formatElapsed(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) return "";
  const s = Math.floor(seconds);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${Math.floor(s / 3600)}:${p(Math.floor((s % 3600) / 60))}:${p(s % 60)}`;
}
export function shortDigest(d: string | null | undefined, n = 12): string {
  if (!d) return "";
  return d.length > n ? d.slice(0, n) : d;
}

// ------------------------------------------------------------------------------------------------------ unified diff parser
export type DiffLineKind = "add" | "del" | "ctx" | "note";
export interface DiffLine { kind: DiffLineKind; text: string; oldNo: number | null; newNo: number | null }
export interface DiffHunk { header: string; oldStart: number; oldLines: number; newStart: number; newLines: number; section: string; lines: DiffLine[] }
export type DiffChange = "added" | "modified" | "deleted" | "renamed";
export interface DiffFile {
  oldPath: string | null; newPath: string | null; path: string; change: DiffChange; binary: boolean;
  hunks: DiffHunk[]; additions: number; deletions: number; malformed: string | null;
}
export interface ParsedDiff { files: DiffFile[]; errors: string[]; truncatedInput: boolean }

export const DIFF_MAX_CHARS = 3_000_000;
const HUNK_RE = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$/;

function stripPrefix(p: string, prefix: "a/" | "b/"): string | null {
  let s = p.trim();
  const tab = s.indexOf("\t");
  if (tab >= 0) s = s.slice(0, tab);
  if (s.startsWith('"') && s.endsWith('"') && s.length >= 2) s = s.slice(1, -1);
  if (s === "/dev/null") return null;
  return s.startsWith(prefix) ? s.slice(2) : s;
}
function gitHeaderPaths(rest: string): { a: string; b: string } | null {
  // "a/x b/x"; split on " b/" taking the middle occurrence so paths with spaces still work when a and b are equal.
  const m = /^a\/(.*) b\/(.*)$/.exec(rest);
  return m ? { a: m[1], b: m[2] } : null;
}
function newFile(): DiffFile {
  return { oldPath: null, newPath: null, path: "", change: "modified", binary: false, hunks: [], additions: 0, deletions: 0, malformed: null };
}

/** Never throws. Malformed input yields files flagged with `malformed` and entries in `errors`. */
export function parseUnifiedDiff(text: string, maxChars = DIFF_MAX_CHARS): ParsedDiff {
  const errors: string[] = [];
  let input = text ?? "";
  let truncatedInput = false;
  if (input.length > maxChars) {
    const cut = input.lastIndexOf("\n", maxChars);
    input = input.slice(0, cut > 0 ? cut : maxChars);
    truncatedInput = true;
  }
  if (!input.trim()) return { files: [], errors, truncatedInput };
  const lines = input.replace(/\r\n/g, "\n").split("\n");
  if (lines.length && lines[lines.length - 1] === "") lines.pop();

  const files: DiffFile[] = [];
  let cur = null as DiffFile | null;
  let sawOldHeader = false;
  const finish = () => {
    if (!cur) return;
    if (!cur.path) cur.path = cur.newPath ?? cur.oldPath ?? "";
    files.push(cur);
    cur = null; sawOldHeader = false;
  };
  const begin = (): DiffFile => { finish(); cur = newFile(); return cur; };

  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.startsWith("diff --git ")) {
      const f = begin();
      const p = gitHeaderPaths(line.slice(11));
      if (p) { f.oldPath = p.a; f.newPath = p.b; f.path = p.b; }
      i++; continue;
    }
    if (line.startsWith("--- ")) {
      // A "--- " line outside a hunk starts (or continues) a file header.
      const f = !cur || cur.hunks.length > 0 || sawOldHeader ? begin() : cur;
      f.oldPath = stripPrefix(line.slice(4), "a/");
      sawOldHeader = true;
      if (f.oldPath === null) f.change = "added";
      i++; continue;
    }
    if (line.startsWith("+++ ") && cur) {
      const f = cur;
      f.newPath = stripPrefix(line.slice(4), "b/");
      if (f.newPath === null) f.change = "deleted";
      else if (f.oldPath === null) f.change = "added";
      f.path = f.newPath ?? f.oldPath ?? f.path;
      i++; continue;
    }
    if (cur) {
      const f = cur;
      if (line.startsWith("new file mode")) { f.change = "added"; i++; continue; }
      if (line.startsWith("deleted file mode")) { f.change = "deleted"; i++; continue; }
      if (line.startsWith("rename from ")) { f.change = "renamed"; f.oldPath = line.slice(12); i++; continue; }
      if (line.startsWith("rename to ")) { f.change = "renamed"; f.newPath = line.slice(10); f.path = f.newPath; i++; continue; }
      if (/^(Binary files .* differ|GIT binary patch)/.test(line)) { f.binary = true; i++; continue; }
      if (/^(index |old mode |new mode |similarity index |dissimilarity index |copy from |copy to )/.test(line)) { i++; continue; }
    }
    const h = HUNK_RE.exec(line);
    if (h) {
      let f = cur;
      if (!f) {
        f = begin();
        f.malformed = "hunk_without_file_header";
        errors.push(`line ${i + 1}: hunk without a file header`);
      }
      const hunk: DiffHunk = {
        header: line, oldStart: Number(h[1]), oldLines: h[2] === undefined ? 1 : Number(h[2]),
        newStart: Number(h[3]), newLines: h[4] === undefined ? 1 : Number(h[4]), section: h[5] ?? "", lines: [],
      };
      let oldLeft = hunk.oldLines, newLeft = hunk.newLines, o = hunk.oldStart, n = hunk.newStart;
      i++;
      while (i < lines.length && (oldLeft > 0 || newLeft > 0)) {
        const l = lines[i];
        const c = l.charAt(0);
        if (c === "+") { if (newLeft <= 0) break; hunk.lines.push({ kind: "add", text: l.slice(1), oldNo: null, newNo: n++ }); newLeft--; f.additions++; }
        else if (c === "-") { if (oldLeft <= 0) break; hunk.lines.push({ kind: "del", text: l.slice(1), oldNo: o++, newNo: null }); oldLeft--; f.deletions++; }
        else if (c === " " || l === "") { if (oldLeft <= 0 || newLeft <= 0) break; hunk.lines.push({ kind: "ctx", text: l.slice(1), oldNo: o++, newNo: n++ }); oldLeft--; newLeft--; }
        else if (c === "\\") { hunk.lines.push({ kind: "note", text: l.replace(/^\\\s?/, ""), oldNo: null, newNo: null }); }
        else break;
        i++;
      }
      while (i < lines.length && lines[i].startsWith("\\")) { hunk.lines.push({ kind: "note", text: lines[i].replace(/^\\\s?/, ""), oldNo: null, newNo: null }); i++; }
      if (oldLeft > 0 || newLeft > 0) {
        f.malformed = f.malformed ?? "hunk_line_count_mismatch";
        errors.push(`${f.path || "?"}: hunk ${hunk.header} is shorter than its header declares`);
      }
      f.hunks.push(hunk);
      continue;
    }
    if (line.trim() === "") { i++; continue; }
    if (!cur) {
      // Free text before any header (e.g. a commit message): ignored, but a diff made only of it is reported as malformed.
      i++; continue;
    }
    cur.malformed = cur.malformed ?? "unexpected_line";
    errors.push(`line ${i + 1}: unexpected content`);
    i++;
  }
  finish();
  if (files.length === 0 && input.trim()) errors.push("no file section found");
  return { files, errors, truncatedInput };
}

export function diffTotals(files: Pick<DiffFile, "additions" | "deletions">[]): { files: number; additions: number; deletions: number } {
  return { files: files.length, additions: files.reduce((a, f) => a + f.additions, 0), deletions: files.reduce((a, f) => a + f.deletions, 0) };
}
export function fileLineCount(f: DiffFile): number {
  return f.hunks.reduce((a, h) => a + h.lines.length + 1, 0);
}
export const DIFF_INITIAL_LINES = 300;
export const DIFF_STEP_LINES = 400;
/** Large-diff truncation: hunks (headers count as a line) cut after `limit` rendered lines; `hidden` = lines not shown. */
export function visibleHunks(f: DiffFile, limit: number): { hunks: DiffHunk[]; hidden: number; total: number } {
  const total = fileLineCount(f);
  if (total <= limit) return { hunks: f.hunks, hidden: 0, total };
  const out: DiffHunk[] = [];
  let left = Math.max(0, limit);
  for (const h of f.hunks) {
    if (left <= 0) break;
    if (h.lines.length + 1 <= left) { out.push(h); left -= h.lines.length + 1; }
    else { out.push({ ...h, lines: h.lines.slice(0, Math.max(0, left - 1)) }); left = 0; }
  }
  const shown = out.reduce((a, h) => a + h.lines.length + 1, 0);
  return { hunks: out, hidden: total - shown, total };
}
/** Backend file list vs parsed diff: paths present in one and not the other (an integrity hint, not a verdict). */
export function diffFileMismatch(listed: Pick<ChangedFile, "path">[], parsed: Pick<DiffFile, "path">[]): { missingInDiff: string[]; extraInDiff: string[] } {
  const a = new Set(listed.map((f) => f.path)), b = new Set(parsed.map((f) => f.path));
  return { missingInDiff: [...a].filter((p) => !b.has(p)), extraInDiff: [...b].filter((p) => !a.has(p)) };
}
export function changeTone(change: string): Tone {
  return change === "added" ? "success" : change === "deleted" ? "error" : change === "renamed" ? "info" : "warning";
}
export function changeKey(change: string): string {
  return ["added", "modified", "deleted", "renamed"].includes(change) ? `ENG_change_${change}` : "ENG_change_modified";
}

// ------------------------------------------------------------------------------------------------------ checks and verification
export const CHECK_KEYS = ["build", "tests", "static_analysis", "secret_scan", "dependency_scan", "gate"] as const;
export type CheckKey = (typeof CHECK_KEYS)[number];
export type CheckStatus = "passed" | "failed" | "skipped" | "unavailable" | "error";
export interface NormalFinding { severity: string; title: string; location: string }
export interface NormalCheck { key: string; status: string; summary: string; excerpt: string; findings: NormalFinding[] }

export function checkTone(status: string): Tone {
  switch (status) {
    case "passed": case "pass": return "success";
    case "failed": case "fail": case "error": return "error";
    case "skipped": case "unavailable": case "inconclusive": return "warning";
    default: return "neutral";
  }
}
export function checkStatusKey(status: string): string {
  return ["passed", "failed", "skipped", "unavailable", "error"].includes(status) ? `ENG_check_${status}` : "ENG_check_unknown";
}
const str = (v: unknown): string => (typeof v === "string" ? v : typeof v === "number" ? String(v) : "");
export function normalizeFinding(f: unknown): NormalFinding {
  if (typeof f === "string") return { severity: "", title: f, location: "" };
  if (!f || typeof f !== "object") return { severity: "", title: "", location: "" };
  const o = f as Record<string, unknown>;
  const title = str(o.message) || str(o.summary) || str(o.title) || str(o.description) || str(o.rule) || str(o.code) || str(o.kind);
  const path = str(o.path) || str(o.file);
  const line = str(o.line);
  return { severity: str(o.severity), title, location: path ? (line ? `${path}:${line}` : path) : "" };
}
/** Accepts a missing/odd check value (null, string) without throwing; the gate may be a bare status string. */
export function normalizeCheck(key: string, v: unknown): NormalCheck | null {
  if (v === null || v === undefined) return null;
  if (typeof v === "string") return { key, status: v, summary: "", excerpt: "", findings: [] };
  if (typeof v !== "object") return null;
  const o = v as Record<string, unknown>;
  const findings = Array.isArray(o.findings) ? o.findings.map(normalizeFinding).filter((f) => f.title || f.location) : [];
  return { key, status: str(o.status) || str(o.verdict) || "unknown", summary: str(o.summary), excerpt: str(o.output_excerpt), findings };
}
export function normalizeChecks(doc: Record<string, unknown> | null): NormalCheck[] {
  if (!doc) return [];
  const out: NormalCheck[] = [];
  for (const k of CHECK_KEYS) { const c = normalizeCheck(k, doc[k]); if (c) out.push(c); }
  return out;
}
/** Security findings = secret scan + dependency scan + static analysis findings, tagged with their source check. */
export function securityFindings(checks: NormalCheck[]): (NormalFinding & { source: string })[] {
  const out: (NormalFinding & { source: string })[] = [];
  for (const c of checks) if (["secret_scan", "dependency_scan", "static_analysis"].includes(c.key)) for (const f of c.findings) out.push({ ...f, source: c.key });
  return out;
}
export function verdictTone(verdict: string): Tone {
  return verdict === "pass" ? "success" : verdict === "fail" ? "error" : verdict === "inconclusive" ? "warning" : "neutral";
}
export function verdictKey(verdict: string): string {
  return ["pass", "fail", "inconclusive"].includes(verdict) ? `ENG_verdict_${verdict}` : "ENG_verdict_unknown";
}
/** Flatten a small evidence object into displayable scalar rows (no nested dumps, long values clipped). */
export function evidenceRows(ev: unknown, max = 40): { key: string; value: string }[] {
  if (!ev || typeof ev !== "object" || Array.isArray(ev)) return [];
  const rows: { key: string; value: string }[] = [];
  for (const [k, v] of Object.entries(ev as Record<string, unknown>)) {
    if (rows.length >= max) break;
    if (typeof v === "string" || typeof v === "number" || typeof v === "boolean") rows.push({ key: k, value: String(v).slice(0, 300) });
    else if (Array.isArray(v)) rows.push({ key: k, value: v.every((x) => typeof x !== "object") ? v.slice(0, 20).join(", ").slice(0, 300) : `[${v.length}]` });
  }
  return rows;
}

// ------------------------------------------------------------------------------------------------------ plan document
export interface PlanStepView { id: string; title: string; description: string; risk: string; dependsOn: string[]; expected: string; verify: string[] }
export interface PlanView {
  objective: string; steps: PlanStepView[]; assumptions: string[]; risks: { description: string; severity: string; mitigation: string }[];
  recommendations: string[]; proposedChanges: { description: string; paths: string[]; change: string }[]; acceptance: { id: string; text: string }[];
  rollback: string[]; security: string[];
}
const arr = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);
const strs = (v: unknown): string[] => arr(v).map((x) => str(x)).filter(Boolean);
/** Defensive view of the plan document returned by GET .../plans/{v} (field `plan`) or, if withheld, of the stored step rows. */
export function planView(resp: Record<string, unknown> | null): PlanView | null {
  if (!resp) return null;
  const doc = (resp.plan && typeof resp.plan === "object" ? resp.plan : null) as Record<string, unknown> | null;
  const rows = arr(resp.steps) as Record<string, unknown>[];
  const stepsSrc: Record<string, unknown>[] = doc ? (arr(doc.steps) as Record<string, unknown>[]) : rows;
  const steps: PlanStepView[] = stepsSrc.map((s, i) => {
    const d = (s.details && typeof s.details === "object" ? s.details : {}) as Record<string, unknown>;
    return {
      id: str(s.id) || str(d.id) || String(i + 1), title: str(s.title), description: str(s.description),
      risk: str(s.risk_level) || str(d.risk_level), dependsOn: strs(s.depends_on),
      expected: str(s.expected_result) || str(d.expected_result), verify: strs(s.verification_criteria ?? d.verification_criteria),
    };
  });
  const src = doc ?? {};
  return {
    objective: str(src.objective) || str(resp.objective), steps, assumptions: strs(src.assumptions),
    risks: (arr(src.risks) as Record<string, unknown>[]).map((r) => ({ description: str(r.description), severity: str(r.severity), mitigation: str(r.mitigation) })),
    recommendations: strs(src.recommendations),
    proposedChanges: (arr(src.proposed_changes) as Record<string, unknown>[]).map((c) => ({ description: str(c.description), paths: strs(c.paths), change: str(c.change_type) })),
    acceptance: (arr(src.acceptance_criteria) as Record<string, unknown>[]).map((a) => ({ id: str(a.id), text: str(a.text) })),
    rollback: strs(src.rollback_considerations), security: strs(src.security_implications),
  };
}
export function severityTone(sev: string): Tone {
  return sev === "critical" || sev === "high" || sev === "error" ? "error" : sev === "medium" || sev === "warning" ? "warning" : sev === "low" || sev === "info" ? "info" : "neutral";
}

// ------------------------------------------------------------------------------------------------------ timeline
/** Merge by `seq`: later copies replace earlier ones, result ordered by seq ascending. Non-numeric seq entries are dropped. */
export function mergeEvents(existing: TaskEvent[], incoming: TaskEvent[]): TaskEvent[] {
  const by = new Map<number, TaskEvent>();
  for (const e of existing) if (Number.isFinite(e.seq)) by.set(e.seq, e);
  for (const e of incoming) if (Number.isFinite(e.seq)) by.set(e.seq, e);
  return [...by.values()].sort((a, b) => a.seq - b.seq);
}
export function lastSeq(events: TaskEvent[]): number {
  let m = 0;
  for (const e of events) if (Number.isFinite(e.seq) && e.seq > m) m = e.seq;
  return m;
}
export interface EventGroup { day: string; items: TaskEvent[] }
/** Day groups in chronological order (oldest day first), events inside ordered by seq. Undated events share the "" group. */
export function groupEventsByDay(events: TaskEvent[]): EventGroup[] {
  const groups: EventGroup[] = [];
  for (const e of mergeEvents([], events)) {
    const d = dayKey(e.occurred_at);
    const g = groups.length ? groups[groups.length - 1] : null;
    if (g && g.day === d) g.items.push(e); else groups.push({ day: d, items: [e] });
  }
  return groups;
}
export const EVENT_OPERATIONS: Record<string, Tone> = {
  // Phase 1 / 3 lifecycle operations present in task_events
  created: "info", reopened: "info", approved: "success", rejected: "error", cancelled: "neutral", started: "info", completed: "success",
  analysis_started: "info", analysis_failed: "error", plan_ready: "info", plan_approved: "success", plan_changes_requested: "warning",
  execution_requested: "info",
  // Phase 4 / 5 (contract section 6)
  execution_started: "info", workspace_prepared: "info", code_generated: "info", patch_validated: "info", build_completed: "info",
  tests_completed: "info", security_scanned: "info", verification_started: "info", verification_completed: "info", result_ready: "warning",
  execution_failed: "error", execution_cancelled: "neutral", result_accepted: "success", result_rejected: "error",
};
export function eventTitleKey(operation: string): string {
  return Object.prototype.hasOwnProperty.call(EVENT_OPERATIONS, operation) ? `ENG_ev_${operation}` : "ENG_ev_unknown";
}
export function eventTone(e: Pick<TaskEvent, "operation" | "details">): Tone {
  const base = EVENT_OPERATIONS[e.operation] ?? "neutral";
  const d = e.details ?? {};
  const st = str(d.status) || str(d.verdict);
  if (["build_completed", "tests_completed", "security_scanned", "verification_completed"].includes(e.operation) && ["failed", "fail", "error"].includes(st)) return "error";
  if (["build_completed", "tests_completed", "security_scanned", "verification_completed"].includes(e.operation) && ["passed", "pass"].includes(st)) return "success";
  return base;
}
/** Details keys that are safe to show (ids, digests, counts, statuses, codes - contract section 6). Anything else is ignored. */
export const EVENT_FACT_KEYS = [
  "execution_id", "plan_version", "status", "verdict", "code", "error_code", "files_changed", "files", "additions", "deletions",
  "tests_run", "tests_failed", "findings", "result_tree", "diff_sha256", "plan_digest", "base_commit", "approval_id", "artifact_id",
] as const;
const DIGEST_KEYS = new Set(["result_tree", "diff_sha256", "plan_digest", "base_commit"]);
export interface EventFact { key: string; value: string; full: string; ltr: boolean }
export function eventFacts(e: Pick<TaskEvent, "details">): EventFact[] {
  const d = e.details ?? {};
  const out: EventFact[] = [];
  for (const k of EVENT_FACT_KEYS) {
    const v = d[k];
    if (v === undefined || v === null) continue;
    let full: string;
    if (typeof v === "string" || typeof v === "number" || typeof v === "boolean") full = String(v);
    else if (Array.isArray(v)) full = String(v.length);
    else continue;
    out.push({ key: k, full, value: DIGEST_KEYS.has(k) ? shortDigest(full) : full.length > 80 ? full.slice(0, 80) : full, ltr: true });
  }
  return out;
}
export function eventFactLabelKey(key: string): string {
  return (EVENT_FACT_KEYS as readonly string[]).includes(key) ? `ENG_fact_${key}` : "ENG_fact_other";
}
export function eventClock(e: Pick<TaskEvent, "occurred_at">): string {
  return clockTime(e.occurred_at);
}
/** Cap pages per incremental fetch so a misbehaving server cannot loop the client. */
export const EVENTS_PAGE = 200;
export const EVENTS_MAX_PAGES = 20;
export function eventsQuery(afterSeq: number): { after_seq: number; limit: number } {
  return { after_seq: Math.max(0, Math.floor(afterSeq)), limit: EVENTS_PAGE };
}
/** Whether another page should be requested: the last page was full and it advanced the cursor. */
export function hasMoreEvents(pageSize: number, advanced: boolean, pagesFetched: number): boolean {
  return pageSize >= EVENTS_PAGE && advanced && pagesFetched < EVENTS_MAX_PAGES;
}

// ------------------------------------------------------------------------------------------------------ journey phases
/** The stage groups of STAGE_META as five phases: a summary of the backend's stages, not a second state machine. */
export const PHASES: readonly StageGroup[] = ["intake", "planning", "execution", "review", "final"];
const phaseStep = (phase: StageGroup, state: StepState): JourneyStep => ({ id: phase, labelKey: `JR_phase_${phase}`, state, at: null });
const waiting = (stage: string) => stage === "awaiting_approval" || stage === "awaiting_review";

/** Phases from the statuses in `journey.stages`; unknown stage keys are ignored. */
export function phaseSteps(stages: JourneyStageEntry[]): JourneyStep[] {
  return PHASES.map((phase) => {
    const own = stages.filter((s) => isKnownStage(s.key) && STAGE_META[s.key as StageKey].group === phase);
    const current = own.find((s) => s.status === "current");
    let state: StepState = "upcoming";
    if (own.some((s) => s.status === "failed") || (current && stageMeta(current.key).tone === "error")) state = "failed";
    else if (current) state = current.key === "completed" ? "done" : waiting(current.key) ? "blocked" : "current";
    else if (own.some((s) => s.status === "done")) state = "done";
    return phaseStep(phase, state);
  });
}

/**
 * Phases for a list row, which carries only the current stage. A failed, rejected or cancelled task does not say where it
 * stopped, so only the outcome phase is marked.
 */
export function phaseStepsForStage(stage: string): JourneyStep[] {
  if (!isKnownStage(stage)) return PHASES.map((p) => phaseStep(p, "upcoming"));
  const { group, tone } = STAGE_META[stage];
  if (group === "final") return PHASES.map((p) => phaseStep(p, p !== "final" ? (stage === "completed" ? "done" : "upcoming") : stage === "completed" ? "done" : tone === "error" ? "failed" : "current"));
  const at = PHASES.indexOf(group);
  return PHASES.map((p, i) => phaseStep(p, i < at ? "done" : i > at ? "upcoming" : waiting(stage) ? "blocked" : "current"));
}

/** The evidence section that belongs to a stage (null when the overview already says everything). */
export function stageEvidenceTab(stage: string): "analysis" | "context" | "plan" | "approvals" | "execution" | "checks" | "verification" | "changes" | null {
  switch (stage) {
    case "analyzing": return "analysis";
    case "context_collection": return "context";
    case "planning": case "plan_validation": return "plan";
    case "awaiting_approval": case "approved": return "plan";
    case "execution_queued": case "executing": return "execution";
    case "build_and_test": return "checks";
    case "independent_verification": return "verification";
    case "awaiting_review": case "completed": return "changes";
    default: return null;
  }
}

/** Search over the rows already loaded (the list endpoint has no search parameter). */
export function searchJourneys<T extends Pick<JourneySummary, "task_id" | "title" | "repository">>(items: T[], query: string): T[] {
  const q = query.trim().toLowerCase();
  if (!q) return items;
  return items.filter((k) => k.title.toLowerCase().includes(q) || String(k.task_id) === q.replace(/^#/, "") || (k.repository?.name ?? "").toLowerCase().includes(q));
}
