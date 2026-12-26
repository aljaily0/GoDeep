import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { createApiClient } from "../api-client";
import {
  MIN_PASSWORD, SESSION_COMPANY_KEY, SESSION_ROLE_KEY, SESSION_TOKEN_KEY, classifyAuthFailure, loginFormBody, pickFirstCompany, resetTokenFromSearch, validateNewPassword,
} from "../auth-logic";
import { DICTS } from "../i18n";
import {
  EMPTY_RECORD_FORM, actionDirectiveTasks, batches, buildRecordBody, canCompleteAfterReview, canCreateRecord, canCreateTask, canPlan, canReviewTask, canRun, csvCell,
  hasNext, hasPrev, hashForTab, historyActionKey, internalActionRows, isSelectable, lifecycleRows, pageRange, pruneSelection, recordSummary, routingRows,
  splitReportTasks, startableIds, tabFromHash, taskOutputMarkdown, tasksToCsv, toggleId, validOffset,
  RECORD_MODULES, canListAgentRuns, canReadRecord, readableModules,
} from "../legacy-ops-logic";
import type { LegacyTask } from "../legacy-ops-logic";
import { canFor } from "./centers-access.fixture";

const task = (o: Partial<LegacyTask> = {}): LegacyTask => ({ id: 1, title: "T", description: "", status: "approved", priority: "medium", created_by: 5, assigned_to: null, due_at: null, ...o });

describe("sign-in contract (the classic keys and body are unchanged)", () => {
  it("keeps the sessionStorage keys the enterprise SessionProvider reads", () => {
    expect([SESSION_TOKEN_KEY, SESSION_COMPANY_KEY, SESSION_ROLE_KEY]).toEqual(["abos_token", "abos_company", "abos_role"]);
    const src = readFileSync(join(__dirname, "..", "session.tsx"), "utf8");
    for (const k of [SESSION_TOKEN_KEY, SESSION_COMPANY_KEY, SESSION_ROLE_KEY]) expect(src).toContain(`"${k}"`);
  });
  it("login body is username/password form fields; mfa_code only when typed", () => {
    expect(loginFormBody("a@b.c", "pw").toString()).toBe("username=a%40b.c&password=pw");
    expect(loginFormBody("a@b.c", "pw", "  ").has("mfa_code")).toBe(false);
    expect(loginFormBody("a@b.c", "pw", " 123456 ").get("mfa_code")).toBe("123456");
  });
  it("classifies failures without leaking validation arrays", () => {
    expect(classifyAuthFailure(401, { detail: "bad" }).kind).toBe("credentials");
    expect(classifyAuthFailure(429, { detail: "slow down" }).kind).toBe("rate_limited");
    expect(classifyAuthFailure(0, null).kind).toBe("network");
    expect(classifyAuthFailure(503, {}).kind).toBe("service");
    const v = classifyAuthFailure(422, { detail: [{ loc: ["body"], msg: "x" }] });
    expect(v.kind).toBe("invalid_request"); expect(v.detail).toBeUndefined();
    const p = classifyAuthFailure(418, { title: "Teapot", detail: "short and stout", correlation_id: "c-1" });
    expect(p).toMatchObject({ kind: "other", title: "Teapot", detail: "short and stout", correlationId: "c-1" });
  });
  it("password checks keep the classic order and minimum", () => {
    expect(MIN_PASSWORD).toBe(12);
    expect(validateNewPassword("a", "b")).toBe("mismatch");
    expect(validateNewPassword("short", "short")).toBe("short");
    expect(validateNewPassword("x".repeat(12), "x".repeat(12))).toBeNull();
    expect(resetTokenFromSearch("?token=abc")).toBe("abc"); expect(resetTokenFromSearch("")).toBe("");
  });
  it("uses the first company, and refuses an account with none", () => {
    expect(pickFirstCompany([{ id: 7, role: "owner" }, { id: 8, role: "viewer" }])).toEqual({ id: 7, role: "owner" });
    expect(pickFirstCompany([])).toBeNull(); expect(pickFirstCompany(undefined)).toBeNull();
  });
});

describe("permission gating (server permissions per role)", () => {
  const owner = canFor("owner"), manager = canFor("manager"), operator = canFor("operator"), viewer = canFor("viewer");
  it("create task: everyone except viewer; plan: owner/admin/manager; run: plus operator", () => {
    expect(canCreateTask(viewer)).toBe(false); expect(canCreateTask(operator)).toBe(true);
    expect(canPlan(manager)).toBe(true); expect(canPlan(operator)).toBe(false);
    expect(canRun(operator)).toBe(true); expect(canRun(viewer)).toBe(false); expect(canRun(() => false)).toBe(false);
  });
  it("review needs a pending task, tasks.approve and not your own task (owner excepted)", () => {
    const own = task({ status: "pending", created_by: 9 });
    expect(canReviewTask(manager, "manager", own, 9)).toBe(false);
    expect(canReviewTask(owner, "owner", own, 9)).toBe(true);
    expect(canReviewTask(manager, "manager", own, 4)).toBe(true);
    expect(canReviewTask(operator, "operator", own, 4)).toBe(false);
    expect(canReviewTask(owner, "owner", task({ status: "approved" }), 4)).toBe(false);
  });
  it("complete-after-review: in progress + tasks.update", () => {
    expect(canCompleteAfterReview(operator, task({ status: "in_progress" }))).toBe(true);
    expect(canCompleteAfterReview(viewer, task({ status: "in_progress" }))).toBe(false);
    expect(canCompleteAfterReview(owner, task({ status: "approved" }))).toBe(false);
  });
  it("agent run history needs tasks.manage, so operator and viewer never request it", () => {
    expect([canListAgentRuns(manager), canListAgentRuns(operator), canListAgentRuns(viewer)]).toEqual([true, false, false]);
  });
  it("records: only readable modules are offered (and therefore fetched)", () => {
    expect(readableModules(owner, "owner")).toEqual([...RECORD_MODULES]);
    expect(readableModules(manager, "manager")).toEqual([...RECORD_MODULES]);
    expect(readableModules(operator, "operator")).toEqual(["customers", "projects", "products", "knowledge", "notifications"]);
    expect(readableModules(viewer, "viewer")).toEqual(["customers", "projects", "products", "knowledge", "notifications"]);
    expect(canReadRecord("finance", viewer, "viewer")).toBe(false);
    expect(canReadRecord("unknown", owner, "owner")).toBe(false);
  });
  it("records create: finance owner/admin; projects/products managers; automations owner/admin; customers/knowledge plus operator", () => {
    expect(canCreateRecord("finance", manager, "manager")).toBe(false); expect(canCreateRecord("finance", canFor("admin"), "admin")).toBe(true);
    expect(canCreateRecord("projects", manager, "manager")).toBe(true); expect(canCreateRecord("projects", operator, "operator")).toBe(false);
    expect(canCreateRecord("customers", operator, "operator")).toBe(true); expect(canCreateRecord("knowledge", viewer, "viewer")).toBe(false);
    expect(canCreateRecord("knowledge", operator, "operator")).toBe(true);
    // the server allows automation creation to owner/admin only
    expect(canCreateRecord("automations", manager, "manager")).toBe(false); expect(canCreateRecord("automations", owner, "owner")).toBe(true);
    expect(canCreateRecord("audit", owner, "owner")).toBe(false); expect(canCreateRecord("notifications", owner, "owner")).toBe(false);
  });
});

describe("selection and paging", () => {
  it("only approved and in-progress tasks are selectable", () => {
    expect(["pending", "approved", "rejected", "in_progress", "completed"].filter(isSelectable)).toEqual(["approved", "in_progress"]);
    expect(startableIds([task({ id: 1 }), task({ id: 2, status: "pending" }), task({ id: 3, status: "in_progress" })])).toEqual([1, 3]);
  });
  it("toggles without duplicates and prunes ids that left the page", () => {
    expect(toggleId([1], 2, true)).toEqual([1, 2]); expect(toggleId([1, 2], 2, true)).toEqual([1, 2]); expect(toggleId([1, 2], 1, false)).toEqual([2]);
    expect(pruneSelection([1, 2, 9], [task({ id: 1 }), task({ id: 2 })])).toEqual([1, 2]);
  });
  it("page range and prev/next guards match the classic pager", () => {
    expect(pageRange(0, 0, 0)).toEqual({ from: 0, to: 0, total: 0 });
    expect(pageRange(50, 50, 120)).toEqual({ from: 51, to: 100, total: 120 });
    expect(hasPrev(0)).toBe(false); expect(hasPrev(50)).toBe(true);
    expect(hasNext(0, 50)).toBe(false); expect(hasNext(0, 51)).toBe(true); expect(hasNext(50, 100)).toBe(false);
    expect(validOffset(-1, 10)).toBe(false); expect(validOffset(10, 10)).toBe(false); expect(validOffset(0, 0)).toBe(true); expect(validOffset(50, 120)).toBe(true);
  });
  it("batches ids by 20 (the classic bulk size)", () => {
    expect(batches([])).toEqual([]);
    expect(batches(Array.from({ length: 45 }, (_, i) => i)).map((b) => b.length)).toEqual([20, 20, 5]);
  });
});

describe("bulk routing heuristics", () => {
  it("splits report-like tasks (English and Arabic terms) from general ones", () => {
    const rows = [task({ id: 1, title: "Monthly Report" }), task({ id: 2, title: "Write code" }), task({ id: 3, title: "مراجعة", description: "ملخص المبيعات" })];
    const { reports, general } = splitReportTasks(rows);
    expect(reports.map((x) => x.id)).toEqual([1, 3]); expect(general.map((x) => x.id)).toEqual([2]);
  });
  it("finds explicit ACTION directives only", () => {
    const rows = [task({ id: 1, description: "action: create_customer\nNAME: A" }), task({ id: 2, description: "please create a customer" }), task({ id: 3, title: "ACTION: update_project" })];
    expect(actionDirectiveTasks(rows).map((x) => x.id)).toEqual([1, 3]);
  });
});

describe("CSV export of the current page", () => {
  it("quotes cells and neutralises formula injection", () => {
    expect(csvCell('say "hi"')).toBe('"say ""hi"""');
    expect(csvCell("=SUM(A1)")).toBe(`"'=SUM(A1)"`); expect(csvCell("+1")).toBe(`"'+1"`); expect(csvCell("-1")).toBe(`"'-1"`); expect(csvCell("@x")).toBe(`"'@x"`);
    expect(csvCell(null)).toBe('""'); expect(csvCell("plain")).toBe('"plain"');
  });
  it("writes the same header and CRLF rows as before", () => {
    expect(tasksToCsv([task({ id: 7, title: "A", description: "d", status: "approved", priority: "high" })])).toBe('id,title,description,status,priority\r\n"7","A","d","approved","high"');
  });
});

describe("preview rows and markdown", () => {
  const t = (k: string) => `<${k}>`;
  it("routing rows label the route and flag blocked tasks", () => {
    const rows = routingRows([{ task_id: 1, title: "A", route: "internal_report", status: "approved", reason: "r" }, { task_id: 2, title: "B", route: "none", status: "pending", reason: "x" }], t);
    expect(rows[0]).toMatchObject({ taskId: 1, tone: "ok", note: "r" }); expect(rows[0].fields[0].value).toBe("<ops_route_report>");
    expect(rows[1].tone).toBe("warn"); expect(rows[1].fields[0].value).toBe("<ops_route_blocked>");
  });
  it("internal action rows show validity; lifecycle rows handle not-found items", () => {
    expect(internalActionRows([{ task_id: 1, title: "A", action: "create_customer", valid: true, message: "ok" }], t)[0].fields[1].value).toBe("<ops_valid>");
    expect(internalActionRows([{ task_id: 2, title: "B", valid: false, message: "bad" }], t)[0]).toMatchObject({ tone: "warn" });
    const l = lifecycleRows([{ task_id: 1, found: true, title: "A", task_status: "approved", lifecycle: "x", audit_event_count: 2, meaning: "m", latest_event: { action: "a" } }, { task_id: 9, found: false, message: "gone" }], t);
    expect(l[0].fields.map((f) => f.value)).toEqual(["<st_approved>", "x", "2", "a"]); expect(l[1]).toMatchObject({ taskId: 9, note: "gone", fields: [] });
  });
  it("history actions map to labels with a status-change default", () => {
    expect(historyActionKey("task.ai_output_failed")).toBe("ops_h_aiFail"); expect(historyActionKey("task.status_changed")).toBe("ops_h_status");
  });
  it("task output markdown keeps the classic structure", () => {
    const md = taskOutputMarkdown(task({ id: 3, title: "Do it", description: "" }), [{ id: 1, full_name: "Ann", body: "done", created_at: "2026-01-01T00:00:00Z" }, { id: 2, body: "x" }],
      { taskNo: "No", status: "S", priority: "P", description: "D", noDescription: "none", outputs: "O", user: "U", noTime: "n/a" }, { status: "Approved", priority: "High" }, () => "TIME");
    expect(md).toBe("# Do it\n\n- No: 3\n- S: Approved\n- P: High\n\n## D\nnone\n\n## O\n\n### Ann — TIME\n\ndone\n\n### U — n/a\n\nx");
  });
});

describe("company records panel", () => {
  it("builds the exact request bodies of the classic panel", () => {
    const f = { ...EMPTY_RECORD_FORM, name: "N", email: "e@x.io", stage: "qualified", description: "d", status: "active", amount: "12.345", currency: "EUR", category: "ads", title: "Doc", body: "B" };
    expect(buildRecordBody("customers", f)).toEqual({ body: { name: "N", email: "e@x.io", stage: "qualified" } });
    expect(buildRecordBody("projects", f)).toEqual({ body: { name: "N", description: "d", status: "active" } });
    expect(buildRecordBody("products", f)).toEqual({ body: { name: "N", product_type: "digital", status: "active", description: "d", monthly_price: "0" } });
    expect(buildRecordBody("finance", f)).toEqual({ body: { entry_type: "income", category: "ads", description: "d", amount_minor: 1235, currency: "EUR" } });
    expect(buildRecordBody("knowledge", f)).toEqual({ body: { title: "Doc", body: "B", tags: [] } });
    expect(buildRecordBody("automations", { ...f, config: '{"a":1}' })).toEqual({ body: { name: "N", trigger_event: "task.created", action_type: "notify_admin", config: { a: 1 }, is_enabled: false } });
    expect(buildRecordBody("automations", { ...f, config: "{oops" })).toEqual({ error: "config" });
    expect(buildRecordBody("audit", f)).toEqual({ error: "module" });
  });
  it("summarises records with the classic fallbacks", () => {
    expect(recordSummary({ id: 4, name: "A", stage: "lead" })).toEqual({ id: "4", primary: "A", secondary: "lead" });
    expect(recordSummary({ title: "T", message: "m" })).toEqual({ id: "—", primary: "T", secondary: "m" });
    expect(recordSummary({ id: 1 }).secondary).toBe('{"id":1}');
  });
});

describe("tabs keep the old anchors", () => {
  it("maps legacy hashes to tabs and back", () => {
    expect(tabFromHash("#ceo")).toBe("planning"); expect(tabFromHash("#agents")).toBe("agents"); expect(tabFromHash("#business-modules")).toBe("records");
    expect(tabFromHash("#task-create")).toBe("tasks"); expect(tabFromHash("")).toBe("tasks"); expect(tabFromHash("#unknown")).toBe("tasks");
    for (const tab of ["tasks", "planning", "agents", "records"] as const) expect(tabFromHash(hashForTab(tab))).toBe(tab);
  });
});

describe("postBlob", () => {
  it("returns the blob on success and parses the problem body on failure", async () => {
    const ok = createApiClient({ baseUrl: "/x", getToken: () => "tok", fetchImpl: (async (url: string, init: RequestInit) => {
      expect(url).toBe("/x/zip"); expect((init.headers as Record<string, string>).Authorization).toBe("Bearer tok");
      expect(init.body).toBe('{"task_ids":[1]}');
      return new Response("PK", { status: 200 });
    }) as unknown as typeof fetch });
    expect(await (await ok.postBlob("/zip", { body: { task_ids: [1] } })).text()).toBe("PK");
    const bad = createApiClient({ baseUrl: "/x", getToken: () => "tok", fetchImpl: (async () => new Response(JSON.stringify({ detail: "no tasks" }), { status: 404, headers: { "content-type": "application/json" } })) as unknown as typeof fetch });
    await expect(bad.postBlob("/zip", { body: {} })).rejects.toMatchObject({ status: 404, detail: "no tasks" });
  });
});

describe("dictionary", () => {
  it("auth_ and ops_ keys exist in both languages", () => {
    const keys = (lang: "ar" | "en") => Object.keys(DICTS[lang]).filter((k) => /^(auth|ops)_/.test(k)).sort();
    expect(keys("ar")).toEqual(keys("en")); expect(keys("ar").length).toBeGreaterThan(250);
  });
  it("every literal and template key used by the new components resolves in both languages", () => {
    const dirs = [join(__dirname, "..", "..", "..", "_ops"), join(__dirname, "..", "..", "..", "_auth"), join(__dirname, "..", "..", "..", "reset-password")];
    const files = dirs.flatMap((d) => readdirSync(d).filter((f) => f.endsWith(".tsx")).map((f) => join(d, f)));
    files.push(join(__dirname, "..", "legacy-ops-logic.ts"));
    const missing: string[] = [];
    const expand = (k: string): string[] => {
      // template keys: ops_x_${...} -> enumerate the finite sets used by the components
      const sets: Record<string, string[]> = {
        "auth_err_": ["credentials", "rate_limited", "service", "network", "no_company", "invalid_request", "other"],
        "auth_errHint_": ["credentials", "rate_limited", "service", "network", "no_company", "invalid_request"],
        "ops_ac_": ["notify_admin", "create_followup_task"], "ops_ceo_prio_": ["high", "medium", "low"], "ops_ev_": ["task_created", "task_overdue", "task_completed"],
        "ops_mod_": ["customers", "projects", "products", "finance", "knowledge", "automations", "agent-executions", "notifications", "audit"],
        "ops_pt_": ["digital", "saas", "service"], "ops_rs_": ["completed", "running", "queued", "failed"], "ops_tab_": ["tasks", "planning", "agents", "records"],
      };
      if (k.endsWith("_")) return []; // bare prefix literal (e.g. recordStateText enum prefixes); resolved per value and covered by permissions.test.ts
      return k.endsWith("${") ? (sets[k.slice(0, -2)] ?? []).map((v) => k.slice(0, -2) + v) : [k];
    };
    for (const f of files) {
      const src = readFileSync(f, "utf8");
      for (const m of src.matchAll(/["`]((?:auth|ops)_[A-Za-z0-9_-]+(?:\$\{)?)/g)) {
        for (const key of expand(m[1])) for (const lang of ["ar", "en"] as const) if (!(key in DICTS[lang])) missing.push(`${lang}:${key} (${f.split(/[\\/]/).pop()})`);
      }
    }
    expect(missing).toEqual([]);
  });
  it("Arabic strings that embed an id carry bidi isolates", () => {
    expect(DICTS.ar.ops_h_task).toContain("\u2066#{id}\u2069"); expect(DICTS.ar.ops_a_result).toContain("\u2066#{id}\u2069");
  });
});
