import { describe, expect, it } from "vitest";
import {
  ACTIONS, ACTION_SPECS, CHECK_KEYS, EVENT_FACT_KEYS, EVENT_OPERATIONS, STAGES, STAGE_META,
  buildActionRequest, changeKey, checkTone, classifyProblem, diffFileMismatch, diffTotals, eventFactLabelKey, eventFacts, eventTitleKey,
  eventTone, eventsQuery, evidenceRows, fileLineCount, formatElapsed, groupEventsByDay, hasMoreEvents, isActionId, isKnownStage,
  isStale, isTerminalStage, lastSeq, listQuery, mergeEvents, newRequestBody, nextPollDelayMs, normalizeChecks, normalizeFinding,
  parseUnifiedDiff, planView, pollSeconds, railItems, securityFindings, selectableRepositories, shouldPoll, stageHintKey,
  stageLabelKey, stageMeta, stageOrder, stageStatusKey, stageStatusTone, validateActionInput, validateNewRequest, verdictKey,
  verdictTone, visibleActions, visibleHunks,
} from "../engineering-logic";
import type { Journey, TaskEvent } from "../engineering-logic";
import { DICTS } from "../i18n";
import { NAV_GROUPS } from "../nav";

const SHA = "a".repeat(64);
function journey(over: Partial<Journey> = {}): Journey {
  return {
    task_id: 7, title: "t", stage: "awaiting_approval", journey_state: "AWAITING_APPROVAL", repository: { id: 1, name: "r" }, updated_at: null,
    plan_version: 2, latest_execution_id: null, request: null, stages: [], analysis: null, interpretation: null,
    plan: { version: 2, status: "validated", digest: SHA, validation: { valid: true, issues: [] }, approval: null },
    execution_request: null, review: null, available_actions: [], stale_after_seconds: 5,
    execution: { execution_id: "ex-9", task_id: 7, status: "running", stage: "executing", error: null, started_at: null, completed_at: null,
      elapsed_seconds: 3, plan_version: 2, plan_digest: SHA, base_commit: null, result_tree: null, warnings: [] },
    ...over,
  };
}
const ev = (seq: number, operation = "created", occurred_at: string | null = "2026-12-23T10:00:00Z", details: Record<string, unknown> = {}): TaskEvent => ({ seq, operation, occurred_at, details });

describe("stage mapping", () => {
  it("covers all 16 contract stages with meta, labels and hints in both languages", () => {
    expect(STAGES).toHaveLength(16);
    expect(Object.keys(STAGE_META).sort()).toEqual([...STAGES].sort());
    for (const s of STAGES) {
      expect(isKnownStage(s)).toBe(true);
      for (const l of ["ar", "en"] as const) {
        expect(DICTS[l][stageLabelKey(s)], `${l} label ${s}`).toBeTruthy();
        expect(DICTS[l][stageHintKey(s)], `${l} hint ${s}`).toBeTruthy();
      }
    }
    for (const l of ["ar", "en"] as const) { expect(DICTS[l][stageLabelKey("zzz")]).toBeTruthy(); expect(DICTS[l][stageHintKey("zzz")]).toBeTruthy(); }
  });
  it("terminal stages are exactly completed, rejected, failed, cancelled; unknown is not terminal", () => {
    expect(STAGES.filter(isTerminalStage).sort()).toEqual(["cancelled", "completed", "failed", "rejected"]);
    expect(isTerminalStage("something_new")).toBe(false);
    expect(isTerminalStage(null)).toBe(false);
    expect(stageMeta("nope").tone).toBe("neutral");
    expect(stageMeta("failed").tone).toBe("error");
    expect(stageMeta("completed").tone).toBe("success");
    expect(stageMeta("awaiting_review").tone).toBe("warning");
  });
  it("order follows the contract and rail statuses map to tones and keys", () => {
    expect(stageOrder("request_created")).toBe(0); expect(stageOrder("cancelled")).toBe(15); expect(stageOrder("x")).toBe(-1);
    expect(stageStatusTone("done")).toBe("success"); expect(stageStatusTone("failed")).toBe("error"); expect(stageStatusTone("pending")).toBe("neutral");
    for (const s of ["done", "current", "pending", "failed", "skipped", "weird"]) for (const l of ["ar", "en"] as const) expect(DICTS[l][stageStatusKey(s)]).toBeTruthy();
  });
  it("the rail is exactly what the backend sent", () => {
    const stages = [{ key: "a", status: "done", at: null }, { key: "b", status: "current", at: "x" }];
    expect(railItems(journey({ stages }))).toBe(stages);
    expect(railItems(null)).toEqual([]);
  });
  it("list query only sends a known stage filter", () => {
    expect(listQuery("", null)).toEqual({ limit: 25 });
    expect(listQuery("executing", "c1", 10)).toEqual({ limit: 10, cursor: "c1", stage: "executing" });
    expect(listQuery("bogus", null)).toEqual({ limit: 25 });
  });
});

describe("new request form", () => {
  it("validates title, text and repository", () => {
    expect(validateNewRequest({ repositoryId: "3", title: "ab", text: "x".repeat(10) })).toEqual([]);
    expect(validateNewRequest({ repositoryId: "", title: "a", text: "short" })).toEqual(["title", "text", "repository"]);
    expect(validateNewRequest({ repositoryId: "3", title: " a ", text: " ".repeat(20) })).toEqual(["title", "text"]);
    expect(validateNewRequest({ repositoryId: "3", title: "x".repeat(241), text: "y".repeat(8001) })).toEqual(["title", "text"]);
    expect(newRequestBody({ repositoryId: "3", title: " T1 ", text: " body body body " })).toEqual({ repository_id: 3, title: "T1", request: "body body body" });
  });
  it("only active repositories are selectable", () => {
    expect(selectableRepositories([{ id: 1, name: "a", status: "active" }, { id: 2, name: "b", status: "disabled" }, { id: 3, name: "c" }]).map((r) => r.id)).toEqual([1, 3]);
  });
});

describe("actions", () => {
  it("renders only what available_actions lists, drops unknown ids and duplicates", () => {
    expect(visibleActions(journey({ available_actions: [] }))).toEqual([]);
    expect(visibleActions(null)).toEqual([]);
    expect(visibleActions(journey({ available_actions: ["start_execution", "bogus", "start_execution", "cancel_execution"] })).map((a) => a.id)).toEqual(["start_execution", "cancel_execution"]);
    expect(ACTIONS.every(isActionId)).toBe(true); expect(isActionId("x")).toBe(false);
  });
  it("every action has i18n label, description and a danger tone only for rejecting/cancelling", () => {
    for (const a of ACTIONS) for (const l of ["ar", "en"] as const) { expect(DICTS[l][`ENG_act_${a}`]).toBeTruthy(); expect(DICTS[l][`ENG_actd_${a}`]).toBeTruthy(); }
    expect(ACTIONS.filter((a) => ACTION_SPECS[a].tone === "danger").sort()).toEqual(["cancel_execution", "reject_plan", "reject_result"]);
  });
  it("maps each action to its endpoint and body", () => {
    const j = journey();
    expect(buildActionRequest("approve_plan", j, "looks good")).toEqual({ ok: true, request: { method: "POST", path: "/engineering/tasks/7/plans/2/approve", body: { plan_digest: SHA, reason: "looks good" } } });
    expect(buildActionRequest("reject_plan", j, "no way")).toEqual({ ok: true, request: { method: "POST", path: "/engineering/tasks/7/plans/2/reject", body: { reason: "no way" } } });
    expect(buildActionRequest("request_changes", j, "x")).toEqual({ ok: true, request: { method: "POST", path: "/engineering/tasks/7/plans/2/request-changes", body: { feedback: "x" } } });
    expect(buildActionRequest("create_execution_request", j, "")).toEqual({ ok: true, request: { method: "POST", path: "/engineering/tasks/7/execution-requests", body: { plan_version: 2, plan_digest: SHA } } });
    expect(buildActionRequest("start_execution", j, "")).toEqual({ ok: true, request: { method: "POST", path: "/engineering/tasks/7/executions" } });
    expect(buildActionRequest("cancel_execution", j, "stop it")).toEqual({ ok: true, request: { method: "POST", path: "/engineering/executions/ex-9/cancel", body: { reason: "stop it" } } });
    expect(buildActionRequest("accept_result", j, "reviewed", { diffSha256: SHA })).toEqual({ ok: true, request: { method: "POST", path: "/engineering/tasks/7/result/accept", body: { execution_id: "ex-9", diff_sha256: SHA, comment: "reviewed" } } });
    expect(buildActionRequest("reject_result", j, "bad diff")).toEqual({ ok: true, request: { method: "POST", path: "/engineering/tasks/7/result/reject", body: { execution_id: "ex-9", reason: "bad diff" } } });
    expect(buildActionRequest("reanalyze", j, "again")).toEqual({ ok: true, request: { method: "POST", path: "/engineering/tasks/7/reanalyze", body: { reason: "again" } } });
  });
  it("refuses incomplete input or context and never invents a digest", () => {
    const j = journey();
    expect(buildActionRequest("approve_plan", j, "  ")).toEqual({ ok: false, code: "input_required" });
    expect(buildActionRequest("approve_plan", j, "ab")).toEqual({ ok: false, code: "input_too_short" });
    expect(buildActionRequest("approve_plan", j, "x".repeat(1001))).toEqual({ ok: false, code: "input_too_long" });
    expect(buildActionRequest("accept_result", j, "reviewed")).toEqual({ ok: false, code: "missing_context" });
    expect(buildActionRequest("accept_result", j, "reviewed", { diffSha256: "" })).toEqual({ ok: false, code: "missing_context" });
    expect(buildActionRequest("approve_plan", journey({ plan: null }), "fine")).toEqual({ ok: false, code: "missing_context" });
    expect(buildActionRequest("cancel_execution", journey({ execution: null }), "fine")).toEqual({ ok: false, code: "missing_context" });
    expect(validateActionInput("start_execution", "")).toBe("ok");
    for (const c of ["input_required", "input_too_short", "input_too_long", "missing_context"]) for (const l of ["ar", "en"] as const) expect(DICTS[l][`ENG_act_err_${c}`]).toBeTruthy();
  });
});

describe("problem classification", () => {
  it("503/501 and disabled codes are unavailable, never success", () => {
    expect(classifyProblem(503, "engineering_executor_disabled")).toBe("unavailable");
    expect(classifyProblem(503, "kill_switch_active")).toBe("unavailable");
    expect(classifyProblem(501)).toBe("unavailable");
    expect(classifyProblem(409, "engineering_agent_disabled")).toBe("unavailable");
    expect(classifyProblem(403)).toBe("forbidden");
    expect(classifyProblem(404, "context_not_found", { notFoundIsEmpty: true })).toBe("empty");
    expect(classifyProblem(404)).toBe("error");
    expect(classifyProblem(500)).toBe("error");
    expect(classifyProblem(0, "network_error")).toBe("error");
  });
});

describe("polling and staleness", () => {
  it("interval comes from stale_after_seconds with a default of 5 and sane bounds", () => {
    expect(pollSeconds(journey({ stale_after_seconds: 8 }))).toBe(8);
    expect(pollSeconds(null)).toBe(5);
    expect(pollSeconds(journey({ stale_after_seconds: 0 }))).toBe(5);
    expect(pollSeconds(journey({ stale_after_seconds: NaN as unknown as number }))).toBe(5);
    expect(pollSeconds(journey({ stale_after_seconds: 1 }))).toBe(2);
    expect(pollSeconds(journey({ stale_after_seconds: 9999 }))).toBe(120);
  });
  it("polls only while loaded, visible and non-terminal", () => {
    expect(shouldPoll({ stage: "executing", visible: true, loaded: true })).toBe(true);
    expect(shouldPoll({ stage: "executing", visible: false, loaded: true })).toBe(false);
    expect(shouldPoll({ stage: "executing", visible: true, loaded: false })).toBe(false);
    for (const s of ["completed", "rejected", "failed", "cancelled"]) expect(shouldPoll({ stage: s, visible: true, loaded: true })).toBe(false);
    expect(shouldPoll({ stage: "brand_new_stage", visible: true, loaded: true })).toBe(true);
  });
  it("is stale only after 3x the interval and never for terminal stages", () => {
    expect(isStale(1000, 1000 + 15_000, 5)).toBe(false);
    expect(isStale(1000, 1000 + 15_001, 5)).toBe(true);
    expect(isStale(null, 99999, 5)).toBe(false);
    expect(isStale(0, 999999, 5, "completed")).toBe(false);
    expect(isStale(0, 999999, 5, "executing")).toBe(true);
  });
  it("backs off after failures up to 60 s", () => {
    expect(nextPollDelayMs(5, 0)).toBe(5000); expect(nextPollDelayMs(5, 1)).toBe(10_000); expect(nextPollDelayMs(5, 2)).toBe(20_000);
    expect(nextPollDelayMs(5, 10)).toBe(60_000);
  });
  it("formats elapsed without percentages", () => {
    expect(formatElapsed(0)).toBe("0:00:00"); expect(formatElapsed(3725)).toBe("1:02:05"); expect(formatElapsed(null)).toBe(""); expect(formatElapsed(-1)).toBe("");
  });
});

const ADD = `diff --git a/src/a.py b/src/a.py
new file mode 100644
index 0000000..e69de29
--- /dev/null
+++ b/src/a.py
@@ -0,0 +1,2 @@
+print("a")
+print("b")
`;
const MOD = `diff --git a/src/m.py b/src/m.py
index 111..222 100644
--- a/src/m.py
+++ b/src/m.py
@@ -1,4 +1,4 @@ def f():
 keep1
-old
+new
 keep2
 keep3
@@ -20,3 +20,4 @@
 x
+y
 z
 w
`;
const DEL = `diff --git a/old.txt b/old.txt
deleted file mode 100644
index 333..000
--- a/old.txt
+++ /dev/null
@@ -1,2 +0,0 @@
-one
-two
`;
describe("unified diff parser", () => {
  it("parses an added file with line numbers", () => {
    const r = parseUnifiedDiff(ADD);
    expect(r.errors).toEqual([]); expect(r.files).toHaveLength(1);
    const f = r.files[0];
    expect(f).toMatchObject({ path: "src/a.py", change: "added", additions: 2, deletions: 0, malformed: null, binary: false });
    expect(f.hunks[0].lines.map((l) => [l.kind, l.oldNo, l.newNo, l.text])).toEqual([["add", null, 1, 'print("a")'], ["add", null, 2, 'print("b")']]);
  });
  it("parses modifications with multiple hunks, context and both numbers", () => {
    const f = parseUnifiedDiff(MOD).files[0];
    expect(f).toMatchObject({ path: "src/m.py", change: "modified", additions: 2, deletions: 1, malformed: null });
    expect(f.hunks).toHaveLength(2);
    expect(f.hunks[0].section).toBe("def f():");
    expect(f.hunks[0].lines.map((l) => [l.kind, l.oldNo, l.newNo])).toEqual([["ctx", 1, 1], ["del", 2, null], ["add", null, 2], ["ctx", 3, 3], ["ctx", 4, 4]]);
    expect(f.hunks[1].lines.map((l) => [l.kind, l.oldNo, l.newNo])).toEqual([["ctx", 20, 20], ["add", null, 21], ["ctx", 21, 22], ["ctx", 22, 23]]);
  });
  it("parses a deleted file", () => {
    const f = parseUnifiedDiff(DEL).files[0];
    expect(f).toMatchObject({ path: "old.txt", change: "deleted", additions: 0, deletions: 2 });
    expect(f.newPath).toBeNull();
  });
  it("parses several files and totals them", () => {
    const r = parseUnifiedDiff(ADD + MOD + DEL);
    expect(r.files.map((f) => [f.path, f.change])).toEqual([["src/a.py", "added"], ["src/m.py", "modified"], ["old.txt", "deleted"]]);
    expect(diffTotals(r.files)).toEqual({ files: 3, additions: 4, deletions: 3 });
  });
  it("keeps the no-newline marker as a note and does not count it", () => {
    const d = `--- a/n.txt\n+++ b/n.txt\n@@ -1 +1 @@\n-a\n\\ No newline at end of file\n+b\n\\ No newline at end of file\n`;
    const f = parseUnifiedDiff(d).files[0];
    expect(f.malformed).toBeNull();
    expect(f.hunks[0].lines.map((l) => l.kind)).toEqual(["del", "note", "add", "note"]);
    expect(f.hunks[0].lines[1].text).toBe("No newline at end of file");
    expect(f).toMatchObject({ additions: 1, deletions: 1, path: "n.txt" });
  });
  it("accepts a diff without 'diff --git' headers and several files back to back", () => {
    const d = `--- a/x\n+++ b/x\n@@ -1 +1 @@\n-1\n+2\n--- a/y\n+++ b/y\n@@ -1 +1 @@\n-3\n+4\n`;
    expect(parseUnifiedDiff(d).files.map((f) => f.path)).toEqual(["x", "y"]);
  });
  it("handles binary files, renames and CRLF", () => {
    const bin = parseUnifiedDiff("diff --git a/i.png b/i.png\nindex 1..2\nBinary files a/i.png and b/i.png differ\n").files[0];
    expect(bin).toMatchObject({ path: "i.png", binary: true, hunks: [] });
    const ren = parseUnifiedDiff("diff --git a/o.py b/n.py\nsimilarity index 100%\nrename from o.py\nrename to n.py\n").files[0];
    expect(ren).toMatchObject({ change: "renamed", oldPath: "o.py", path: "n.py" });
    expect(parseUnifiedDiff(ADD.replace(/\n/g, "\r\n")).files[0].additions).toBe(2);
  });
  it("treats a bare empty line as blank context", () => {
    const f = parseUnifiedDiff("--- a/e\n+++ b/e\n@@ -1,3 +1,3 @@\n a\n\n-b\n+c\n").files[0];
    expect(f.malformed).toBeNull();
    expect(f.hunks[0].lines.map((l) => l.kind)).toEqual(["ctx", "ctx", "del", "add"]);
  });
  it("does not throw on malformed input and flags it", () => {
    expect(parseUnifiedDiff("").files).toEqual([]);
    expect(parseUnifiedDiff("   \n").files).toEqual([]);
    const short = parseUnifiedDiff("--- a/s\n+++ b/s\n@@ -1,5 +1,5 @@\n a\n-b\n");
    expect(short.files[0].malformed).toBe("hunk_line_count_mismatch"); expect(short.errors.length).toBeGreaterThan(0);
    const orphan = parseUnifiedDiff("@@ -1 +1 @@\n-a\n+b\n");
    expect(orphan.files[0].malformed).toBe("hunk_without_file_header");
    const junk = parseUnifiedDiff("just some text\nand more\n");
    expect(junk.files).toEqual([]); expect(junk.errors).toContain("no file section found");
    const trailing = parseUnifiedDiff(ADD + "garbage line\n");
    expect(trailing.files[0].malformed).toBe("unexpected_line");
    const badHunk = parseUnifiedDiff("--- a/q\n+++ b/q\n@@ -1,2 +1,2 @@\n a\n?weird\n");
    expect(badHunk.files[0].malformed).toBe("hunk_line_count_mismatch");
  });
  it("cuts oversized input at a line boundary and says so", () => {
    const big = ADD + MOD;
    const r = parseUnifiedDiff(big, ADD.length + 5);
    expect(r.truncatedInput).toBe(true);
    expect(r.files[0].path).toBe("src/a.py");
  });
  it("keeps content lines that look like headers inside a hunk", () => {
    const d = "--- a/h\n+++ b/h\n@@ -1,2 +1,2 @@\n--- not a header\n+++ also not\n ctx\n";
    const f = parseUnifiedDiff(d).files;
    expect(f).toHaveLength(1);
    expect(f[0].malformed).toBeNull();
    expect(f[0].hunks[0].lines.map((l) => l.text)).toEqual(["-- not a header", "++ also not", "ctx"]);
  });
});

describe("large diff truncation", () => {
  const lines = Array.from({ length: 1000 }, (_, i) => `+l${i}`).join("\n");
  const f = parseUnifiedDiff(`--- /dev/null\n+++ b/big.txt\n@@ -0,0 +1,1000 @@\n${lines}\n`).files[0];
  it("counts header + lines and shows everything under the limit", () => {
    expect(fileLineCount(f)).toBe(1001);
    const all = visibleHunks(f, 5000);
    expect(all.hidden).toBe(0); expect(all.hunks).toBe(f.hunks);
  });
  it("cuts after the limit and reports hidden lines; showing more reveals them", () => {
    const v = visibleHunks(f, 300);
    expect(v.hunks[0].lines).toHaveLength(299); expect(v.hidden).toBe(1001 - 300); expect(v.total).toBe(1001);
    const v2 = visibleHunks(f, 700);
    expect(v2.hidden).toBe(1001 - 700);
    expect(visibleHunks(f, 1001).hidden).toBe(0);
    expect(visibleHunks(f, 0).hunks).toEqual([]);
  });
  it("spreads a limit across hunks", () => {
    const m = parseUnifiedDiff(MOD).files[0];
    const v = visibleHunks(m, 8);
    expect(v.hunks).toHaveLength(2); expect(v.hunks[1].lines).toHaveLength(1); expect(v.hidden).toBe(fileLineCount(m) - 8);
  });
  it("detects a mismatch between the backend file list and the diff", () => {
    expect(diffFileMismatch([{ path: "a" }, { path: "b" }], [{ path: "b" }, { path: "c" }])).toEqual({ missingInDiff: ["a"], extraInDiff: ["c"] });
    expect(diffFileMismatch([{ path: "a" }], [{ path: "a" }])).toEqual({ missingInDiff: [], extraInDiff: [] });
  });
  it("change keys exist in both languages", () => {
    for (const c of ["added", "modified", "deleted", "renamed", "other"]) for (const l of ["ar", "en"] as const) expect(DICTS[l][changeKey(c)]).toBeTruthy();
  });
});

describe("timeline merge, order and de-duplication", () => {
  it("orders by seq, de-duplicates and lets later copies win", () => {
    const a = [ev(3), ev(1), ev(2)];
    const b = [ev(3, "plan_ready"), ev(4)];
    const m = mergeEvents(a, b);
    expect(m.map((e) => e.seq)).toEqual([1, 2, 3, 4]);
    expect(m[2].operation).toBe("plan_ready");
    expect(mergeEvents(m, m)).toHaveLength(4);
    expect(mergeEvents([], [])).toEqual([]);
    expect(mergeEvents([ev(1)], [{ ...ev(2), seq: NaN }]).map((e) => e.seq)).toEqual([1]);
  });
  it("tracks the last seq for incremental fetches and builds the query", () => {
    expect(lastSeq([])).toBe(0); expect(lastSeq([ev(2), ev(9), ev(5)])).toBe(9);
    expect(eventsQuery(9)).toEqual({ after_seq: 9, limit: 200 }); expect(eventsQuery(-3)).toEqual({ after_seq: 0, limit: 200 });
  });
  it("stops paging unless the page was full and advanced the cursor", () => {
    expect(hasMoreEvents(200, true, 1)).toBe(true);
    expect(hasMoreEvents(199, true, 1)).toBe(false);
    expect(hasMoreEvents(200, false, 1)).toBe(false);
    expect(hasMoreEvents(200, true, 20)).toBe(false);
  });
  it("groups by local day in chronological order, events by seq", () => {
    const g = groupEventsByDay([ev(3, "x", "2026-12-24T12:00:00"), ev(2, "x", "2026-12-23T12:00:00"), ev(1, "x", "2026-12-23T08:00:00")]);
    expect(g.map((x) => [x.day, x.items.map((e) => e.seq)])).toEqual([["2026-12-23", [1, 2]], ["2026-12-24", [3]]]);
    expect(groupEventsByDay([])).toEqual([]);
    expect(groupEventsByDay([ev(1, "x", null)])[0].day).toBe("");
  });
});

describe("event display mapping", () => {
  const CONTRACT = ["execution_started", "workspace_prepared", "code_generated", "patch_validated", "build_completed", "tests_completed", "security_scanned",
    "verification_started", "verification_completed", "result_ready", "execution_failed", "execution_cancelled", "result_accepted", "result_rejected"];
  const PHASE3 = ["created", "reopened", "approved", "rejected", "cancelled", "started", "completed", "analysis_started", "analysis_failed", "plan_ready",
    "plan_approved", "plan_changes_requested", "execution_requested"];
  it("maps every contract and Phase 3 operation to a title in both languages", () => {
    for (const op of [...CONTRACT, ...PHASE3]) {
      expect(EVENT_OPERATIONS[op], op).toBeDefined();
      for (const l of ["ar", "en"] as const) expect(DICTS[l][eventTitleKey(op)], `${l} ${op}`).toBeTruthy();
    }
    expect(eventTitleKey("never_heard_of_it")).toBe("ENG_ev_unknown");
    for (const l of ["ar", "en"] as const) expect(DICTS[l].ENG_ev_unknown).toBeTruthy();
  });
  it("every fact key has a label in both languages", () => {
    for (const k of [...EVENT_FACT_KEYS, "other"]) for (const l of ["ar", "en"] as const) expect(DICTS[l][eventFactLabelKey(k)], k).toBeTruthy();
  });
  it("tone follows the operation and the recorded status", () => {
    expect(eventTone(ev(1, "execution_failed"))).toBe("error");
    expect(eventTone(ev(1, "result_accepted"))).toBe("success");
    expect(eventTone(ev(1, "tests_completed", null, { status: "failed" }))).toBe("error");
    expect(eventTone(ev(1, "tests_completed", null, { status: "passed" }))).toBe("success");
    expect(eventTone(ev(1, "verification_completed", null, { verdict: "pass" }))).toBe("success");
    expect(eventTone(ev(1, "build_completed"))).toBe("info");
    expect(eventTone(ev(1, "unknown_op"))).toBe("neutral");
  });
  it("shows only whitelisted safe facts and shortens digests", () => {
    const f = eventFacts({ details: { execution_id: "ex-1", diff_sha256: SHA, secret_token: "hunter2", prompt: "do evil", files: ["a", "b"], additions: 4, nested: { a: 1 }, status: null } });
    expect(f.map((x) => x.key)).toEqual(["execution_id", "status", "files", "additions", "diff_sha256"].filter((k) => k !== "status"));
    expect(f.find((x) => x.key === "diff_sha256")).toMatchObject({ value: "a".repeat(12), full: SHA });
    expect(f.find((x) => x.key === "files")!.value).toBe("2");
    expect(JSON.stringify(f)).not.toContain("hunter2"); expect(JSON.stringify(f)).not.toContain("do evil");
    expect(eventFacts({ details: null })).toEqual([]);
  });
});

describe("checks, verification and plan views", () => {
  const doc = {
    profile: "python-unittest",
    build: { status: "passed", summary: "ok", output_excerpt: "compiled", findings: [] },
    tests: { status: "failed", summary: "1 failed", output_excerpt: "FAIL x", findings: [{ message: "test_x failed", path: "t.py", line: 4, severity: "high" }] },
    static_analysis: { status: "passed", summary: "", output_excerpt: "", findings: [{ rule: "W1", file: "a.py" }, "plain string"] },
    secret_scan: { status: "failed", summary: "secret", output_excerpt: "", findings: [{ code: "aws_key", path: "c.env" }] },
    dependency_scan: null, gate: "failed",
  };
  it("normalises each check, tolerating missing and odd shapes", () => {
    const c = normalizeChecks(doc);
    expect(c.map((x) => [x.key, x.status])).toEqual([["build", "passed"], ["tests", "failed"], ["static_analysis", "passed"], ["secret_scan", "failed"], ["gate", "failed"]]);
    expect(c[1].findings[0]).toEqual({ severity: "high", title: "test_x failed", location: "t.py:4" });
    expect(normalizeChecks(null)).toEqual([]);
    expect(normalizeFinding(42)).toEqual({ severity: "", title: "", location: "" });
    expect(normalizeFinding("x")).toEqual({ severity: "", title: "x", location: "" });
    expect(CHECK_KEYS).toHaveLength(6);
    for (const k of CHECK_KEYS) for (const l of ["ar", "en"] as const) expect(DICTS[l][`ENG_ck_name_${k}`]).toBeTruthy();
  });
  it("collects security findings with their source", () => {
    const s = securityFindings(normalizeChecks(doc));
    expect(s.map((x) => [x.source, x.title])).toEqual([["static_analysis", "W1"], ["static_analysis", "plain string"], ["secret_scan", "aws_key"]]);
  });
  it("tones and labels for check statuses and verdicts", () => {
    expect(checkTone("passed")).toBe("success"); expect(checkTone("failed")).toBe("error"); expect(checkTone("skipped")).toBe("warning"); expect(checkTone("x")).toBe("neutral");
    expect(verdictTone("pass")).toBe("success"); expect(verdictTone("fail")).toBe("error"); expect(verdictTone("inconclusive")).toBe("warning");
    for (const v of ["pass", "fail", "inconclusive", "zz"]) for (const l of ["ar", "en"] as const) expect(DICTS[l][verdictKey(v)]).toBeTruthy();
  });
  it("flattens evidence into scalar rows only", () => {
    expect(evidenceRows({ a: 1, b: "x", c: [1, 2], d: [{ z: 1 }], e: { n: 1 }, f: true })).toEqual([
      { key: "a", value: "1" }, { key: "b", value: "x" }, { key: "c", value: "1, 2" }, { key: "d", value: "[1]" }, { key: "f", value: "true" }]);
    expect(evidenceRows(null)).toEqual([]); expect(evidenceRows([1])).toEqual([]);
  });
  it("builds a plan view from the plan document, or from stored step rows when content is withheld", () => {
    const full = planView({ objective: "o", plan: { objective: "obj", assumptions: ["a1"], risks: [{ description: "r", severity: "high", mitigation: "m" }],
      steps: [{ id: "s1", title: "T", description: "D", risk_level: "low", depends_on: [], expected_result: "E", verification_criteria: ["v"] }],
      proposed_changes: [{ description: "c", paths: ["p"], change_type: "modify" }], acceptance_criteria: [{ id: "ac1", text: "t" }] } })!;
    expect(full.objective).toBe("obj"); expect(full.assumptions).toEqual(["a1"]); expect(full.risks[0].severity).toBe("high");
    expect(full.steps[0]).toMatchObject({ id: "s1", risk: "low", expected: "E", verify: ["v"] });
    const withheld = planView({ objective: "o", plan: null, steps: [{ position: 1, title: "T", description: "D", depends_on: [], details: { risk_level: "medium" } }] })!;
    expect(withheld.objective).toBe("o"); expect(withheld.steps[0]).toMatchObject({ id: "1", title: "T", risk: "medium" });
    expect(planView(null)).toBeNull();
  });
});

describe("i18n and navigation for the workspace", () => {
  it("ENG_* keys are identical in ar and en with no empty value", () => {
    const a = Object.keys(DICTS.ar).filter((k) => k.startsWith("ENG_")), e = Object.keys(DICTS.en).filter((k) => k.startsWith("ENG_"));
    expect(a.filter((k) => !e.includes(k))).toEqual([]); expect(e.filter((k) => !a.includes(k))).toEqual([]);
    expect(a.length).toBeGreaterThan(150);
    expect(Object.entries(DICTS.en).filter(([k, v]) => k.startsWith("ENG_") && !v.trim())).toEqual([]);
    expect(Object.entries(DICTS.ar).filter(([k, v]) => k.startsWith("ENG_") && !v.trim())).toEqual([]);
  });
  it("placeholders match between languages", () => {
    const ph = (s: string) => (s.match(/\{[a-z]+\}/g) ?? []).sort().join(",");
    for (const k of Object.keys(DICTS.en).filter((x) => x.startsWith("ENG_"))) expect(ph(DICTS.ar[k]), k).toBe(ph(DICTS.en[k]));
  });
  it("the workspace is in the engineering nav group with tasks.read and no existing entry was removed", () => {
    const g = NAV_GROUPS.find((x) => x.id === "engineering")!;
    expect(g.items.find((i) => i.id === "engineering-journey")).toMatchObject({ href: "/enterprise/engineering", perm: "tasks.read", status: "live", labelKey: "ENG_nav" });
    for (const id of ["software-factory", "deployment", "evolution"]) expect(g.items.map((i) => i.id)).toContain(id);
    expect(DICTS.ar.ENG_nav).toBeTruthy(); expect(DICTS.en.ENG_nav).toBeTruthy();
  });
});
