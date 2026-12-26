import { describe, expect, it } from "vitest";
import {
  EMPTY_DRAFT, HEALTH_STATES, KNOWN_REASONS, NO_AUDIT_FILTERS, POLICY_CATEGORIES, activeAuditFilters, approvalKind, approvalTone, auditQuery, auditQueryString,
  auditTarget, buildPolicyPayload, buildPolicyPut, unwrapPolicyResponse, classifyGovProblem, codeBlockText, decisionTone, denialReasons, draftFromPolicy, errorsFor, fieldErrorMap, findingText,
  formatPricing, formatTokens, healthLabelKey, healthTone, isDirty, isValidHost, licenseDecisionTone, licenseSummary, modelActionBody, modelActions, normalizeHealthState,
  normalizeHost, normalizeHosts, normalizePrefixes, normalizeTerms, providerLocation, providerToggle, queryBody, reasonLabel, resultHasWarnings, retrieveBody,
  retryInSeconds, shortHash, splitList, toggleIn, validatePolicy, validateQueryInput, validateRetrieveInput,
  confirmBody, confirmSecondsLeft, confirmationUsable, draftKey, globallyDisabled, providerSwitchBody, tenantToggle, validReason,
} from "../ai-governance-logic";
import type { EgressPolicy, PolicyDraft, PreparedQuery } from "../ai-governance-logic";
import { DICTS } from "../i18n";
import { NAV_GROUPS, filterNav } from "../nav";

const draft = (o: Partial<PolicyDraft> = {}): PolicyDraft => ({ ...EMPTY_DRAFT, categories: [], providers: [], sources: [], ...o });
const policy = (o: Partial<EgressPolicy> = {}): EgressPolicy => ({
  enabled: true, allowed_categories: ["official_docs"], max_query_chars: 120, allowed_providers: ["openai"], allowed_url_hosts: ["docs.python.org"],
  private_terms: ["Acme"], retrieval_enabled: true, retrieval_sources: [{ kind: "docs", host: "docs.python.org", path_prefixes: ["/3"] }], version: 4, updated_by: 2, updated_at: "2026-12-23T10:00:00Z", ...o,
});

describe("provider health", () => {
  it("maps all six contract states to a tone and a label key present in both languages", () => {
    const tones = Object.fromEntries(HEALTH_STATES.map((s) => [s, healthTone(s)]));
    expect(tones).toEqual({ AVAILABLE: "success", DEGRADED: "warning", RATE_LIMITED: "warning", UNAVAILABLE: "error", DISABLED: "neutral", CONFIGURATION_ERROR: "error" });
    for (const s of HEALTH_STATES) for (const l of ["ar", "en"] as const) expect(DICTS[l][healthLabelKey(s)], `${l} ${s}`).toBeTruthy();
  });
  it("normalises case and separators and never invents a state", () => {
    expect(normalizeHealthState("rate-limited")).toBe("RATE_LIMITED");
    expect(normalizeHealthState("configuration error")).toBe("CONFIGURATION_ERROR");
    expect(normalizeHealthState("weird")).toBe("UNKNOWN");
    expect(normalizeHealthState(undefined)).toBe("UNKNOWN");
    expect(healthTone("weird")).toBe("neutral");
    expect(DICTS.en[healthLabelKey("weird")]).toBeTruthy();
  });
  it("offers enable only for a DISABLED provider", () => {
    expect(providerToggle("DISABLED")).toBe("enable");
    expect(providerToggle("AVAILABLE")).toBe("disable");
    expect(providerToggle(undefined)).toBe("disable");
  });
  it("derives location from the provider or its models", () => {
    expect(providerLocation({ location: "local", models: [] })).toBe("local");
    expect(providerLocation({ models: [{ model_id: "a", location: "external" }] })).toBe("external");
    expect(providerLocation({ models: [{ model_id: "a", location: "local" }, { model_id: "b", location: "external" }] })).toBe("mixed");
    expect(providerLocation({ models: [] })).toBe("unknown");
  });
  it("computes retry countdown without going negative", () => {
    const now = Date.parse("2026-12-23T10:00:00Z");
    expect(retryInSeconds("2026-12-23T10:00:30Z", now)).toBe(30);
    expect(retryInSeconds("2026-12-23T09:00:00Z", now)).toBe(0);
    expect(retryInSeconds(null, now)).toBeNull();
    expect(retryInSeconds("garbage", now)).toBeNull();
  });
});

describe("model approval", () => {
  it("treats a missing row as not approved and maps tones", () => {
    expect(approvalKind({})).toBe("not_approved");
    expect(approvalKind({ approval: { status: "approved" } })).toBe("approved");
    expect(approvalKind({ approval: { status: "DISABLED" } })).toBe("disabled");
    expect(approvalKind({ approval: { status: "x" } })).toBe("not_approved");
    expect([approvalTone("approved"), approvalTone("disabled"), approvalTone("not_approved")]).toEqual(["success", "error", "warning"]);
  });
  it("offers actions per state and builds the request body", () => {
    expect(modelActions("approved")).toEqual(["disable"]);
    expect(modelActions("disabled")).toEqual(["approve"]);
    expect(modelActions("not_approved")).toEqual(["approve", "disable"]);
    expect(modelActionBody("openai", "gpt", "  ok  ")).toEqual({ provider_id: "openai", model_id: "gpt", note: "ok" });
    expect(modelActionBody("openai", "gpt", "")).toEqual({ provider_id: "openai", model_id: "gpt", note: "" });
  });
  it("formats tokens and pricing, never inventing a value", () => {
    expect(formatTokens(128000)).toBe("128k");
    expect(formatTokens(1_000_000)).toBe("1M");
    expect(formatTokens(512)).toBe("512");
    expect(formatTokens(null)).toBe("\u2014");
    expect(formatPricing(null)).toBeNull();
    expect(formatPricing({ currency: "USD" })).toBeNull();
    expect(formatPricing({ currency: "USD", input_per_mtok: 3, output_per_mtok: "15", cached_input_per_mtok: 0.3 })).toEqual({ input: "3", output: "15", cached: "0.3", currency: "USD" });
  });
});

describe("egress policy editor", () => {
  it("normalises hosts: lowercase, no scheme, path, port-less credentials, duplicates", () => {
    expect(normalizeHost("HTTPS://Docs.Python.ORG/3/library?x=1")).toBe("docs.python.org");
    expect(normalizeHost(" user@Example.com. ")).toBe("example.com");
    expect(normalizeHosts("A.example.com, a.example.com\nhttps://b.example.com/x;")).toEqual(["a.example.com", "b.example.com"]);
    expect(splitList(" a ,\n\n b;c ")).toEqual(["a", "b", "c"]);
  });
  it("validates hosts like the server (no IPs, wildcard only where allowed)", () => {
    expect(isValidHost("docs.python.org")).toBe(true);
    expect(isValidHost("*.python.org")).toBe(true);
    expect(isValidHost("*.python.org", { wildcard: false })).toBe(false);
    expect(isValidHost("localhost")).toBe(false);
    expect(isValidHost("127.0.0.1")).toBe(false);
    expect(isValidHost("*.10.0.0.1")).toBe(false);
    expect(isValidHost("bad host.com")).toBe(false);
  });
  it("normalises terms case-insensitively and prefixes with a leading slash", () => {
    expect(normalizeTerms("Acme\nacme\n  Project X ")).toEqual(["Acme", "Project X"]);
    expect(normalizePrefixes("3/library\n/3/library\n/api")).toEqual(["/3/library", "/api"]);
  });
  it("enforces max_query_chars 20..400 as whole numbers", () => {
    const bad = ["19", "401", "", "abc", "20.5", "-30"];
    for (const v of bad) expect(errorsFor(validatePolicy(draft({ maxQueryChars: v })), "maxQuery").length, v).toBe(1);
    for (const v of ["20", "400", "200"]) expect(errorsFor(validatePolicy(draft({ maxQueryChars: v })), "maxQuery").length, v).toBe(0);
  });
  it("flags unknown categories, bad source kinds/hosts/prefixes, duplicates and retrieval without sources", () => {
    const e = validatePolicy(draft({
      categories: ["official_docs", "secrets"], urlHosts: "https://ok.example.com\n10.0.0.1",
      sources: [{ kind: "docs", host: "a.example.com", prefixes: "/x/../y" }, { kind: "nope", host: "B", prefixes: "" }, { kind: "docs", host: "A.example.com", prefixes: "" }],
      retrievalEnabled: true,
    })).map((x) => x.code + (x.index ?? ""));
    expect(e).toEqual(expect.arrayContaining(["category", "urlHost", "sourcePrefix0", "sourceKind1", "sourceHost1", "sourceDuplicate2"]));
    expect(validatePolicy(draft({ retrievalEnabled: true })).map((x) => x.code)).toContain("retrievalNoSources");
    expect(validatePolicy(draft())).toEqual([]);
    for (const l of ["ar", "en"] as const) for (const c of ["category", "maxQuery", "urlHost", "sourceKind", "sourceHost", "sourcePrefix", "sourceDuplicate", "retrievalNoSources"]) expect(DICTS[l][`AIG_perr_${c}`]).toBeTruthy();
  });
  it("builds a normalised PUT payload with only contract fields, categories in fixed order", () => {
    const body = buildPolicyPayload(draft({
      enabled: true, categories: ["standards", "official_docs"], maxQueryChars: " 150 ", providers: ["openai", "openai", "local"],
      urlHosts: "HTTPS://Docs.Python.org/\ndocs.python.org", privateTerms: "Acme\nacme", retrievalEnabled: true,
      sources: [{ kind: "docs", host: " HTTPS://Docs.Python.org/3 ", prefixes: "3\n/3" }],
    }));
    expect(body).toEqual({
      enabled: true, allowed_categories: ["official_docs", "standards"], max_query_chars: 150, allowed_providers: ["openai", "local"], allowed_url_hosts: ["docs.python.org"],
      private_terms: ["Acme"], retrieval_enabled: true, retrieval_sources: [{ kind: "docs", host: "docs.python.org", path_prefixes: ["/3"], ports: [], license_hint: null }],
    });
    expect(Object.keys(body)).not.toContain("version");
    expect(POLICY_CATEGORIES).toEqual(["official_docs", "best_practices", "public_examples", "package_lookup", "standards"]);
  });
  it("round-trips a server policy and detects edits (dirty)", () => {
    const p = policy();
    const d = draftFromPolicy(p);
    expect(isDirty(d, p)).toBe(false);
    expect(buildPolicyPayload(d)).toMatchObject({ enabled: true, max_query_chars: 120, allowed_url_hosts: ["docs.python.org"], retrieval_sources: [{ kind: "docs", host: "docs.python.org", path_prefixes: ["/3"], ports: [], license_hint: null }] });
    expect(isDirty({ ...d, maxQueryChars: "121" }, p)).toBe(true);
    expect(isDirty({ ...d, privateTerms: "Acme\nNew" }, p)).toBe(true);
    expect(isDirty(draftFromPolicy(null), null)).toBe(false);
    expect(isDirty({ ...draftFromPolicy(null), enabled: true }, null)).toBe(true);
  });
  it("toggles list membership immutably", () => {
    const a = ["x"];
    expect(toggleIn(a, "y", true)).toEqual(["x", "y"]);
    expect(toggleIn(a, "x", true)).toBe(a);
    expect(toggleIn(a, "x", false)).toEqual([]);
    expect(a).toEqual(["x"]);
  });
});

describe("egress audit", () => {
  it("builds the query string from filters, dropping empty and unknown values", () => {
    expect(auditQuery(NO_AUDIT_FILTERS, null)).toEqual({ limit: 25, cursor: undefined, kind: undefined, decision: undefined });
    expect(auditQueryString(NO_AUDIT_FILTERS, null)).toBe("?limit=25");
    expect(auditQueryString({ kind: "query", decision: "denied" }, "abc", 10)).toBe("?limit=10&cursor=abc&kind=query&decision=denied");
    expect(auditQueryString({ kind: "evil", decision: "x" }, null)).toBe("?limit=25");
    expect(activeAuditFilters({ kind: "query", decision: "" })).toBe(1);
  });
  it("tones decisions and never treats unknown as success", () => {
    expect(decisionTone("allowed")).toBe("success");
    expect(decisionTone("denied")).toBe("error");
    expect(decisionTone("something")).toBe("neutral");
    expect(decisionTone(null)).toBe("neutral");
  });
  it("picks the destination by record kind and shortens hashes", () => {
    expect(auditTarget({ kind: "query", provider: "openai", host: null, url: null })).toBe("openai");
    expect(auditTarget({ kind: "retrieval", provider: null, host: "docs.x.org", url: "https://docs.x.org/a" })).toBe("docs.x.org");
    expect(auditTarget({ kind: "retrieval", provider: null, host: null, url: "https://a.b/c" })).toBe("https://a.b/c");
    expect(auditTarget({ kind: "query", provider: null, host: null, url: null })).toBeNull();
    expect(shortHash("a".repeat(64))).toHaveLength(12);
    expect(shortHash(null)).toBe("");
  });
  it("summarises a license and translates known reasons only", () => {
    expect(licenseSummary({ spdx_ids: ["MIT"], reference: "allow", incorporation: "allow" })).toBe("MIT | ref:allow | code:allow");
    expect(licenseSummary(null)).toBeNull();
    const t = (k: string) => DICTS.en[k] ?? k;
    expect(reasonLabel(t, "sensitive_content_detected")).toBe("Sensitive content detected");
    expect(reasonLabel(t, "secret:aws_key")).toBe("secret:aws_key");
    for (const r of KNOWN_REASONS) for (const l of ["ar", "en"] as const) expect(DICTS[l][`AIG_reason_${r}`], r).toBeTruthy();
  });
});

describe("problem classification", () => {
  it("separates firewall denial, unavailable, forbidden, invalid and others", () => {
    expect(classifyGovProblem(403, "egress_denied")).toBe("denied");
    expect(classifyGovProblem(403, "retrieval_denied")).toBe("denied");
    expect(classifyGovProblem(403, "permission_denied")).toBe("forbidden");
    expect(classifyGovProblem(403)).toBe("forbidden");
    expect(classifyGovProblem(503, "external_egress_disabled")).toBe("unavailable");
    expect(classifyGovProblem(503, "local_inference_unavailable")).toBe("unavailable");
    expect(classifyGovProblem(503)).toBe("unavailable");
    expect(classifyGovProblem(200, "external_egress_disabled")).toBe("unavailable");
    expect(classifyGovProblem(422)).toBe("invalid");
    expect(classifyGovProblem(409)).toBe("conflict");
    expect(classifyGovProblem(404)).toBe("notfound");
    expect(classifyGovProblem(0)).toBe("network");
    expect(classifyGovProblem(500)).toBe("error");
  });
  it("extracts denial reasons and field errors from problem errors only", () => {
    const err = { errors: [{ loc: ["body", "max_query_chars"], msg: "too_long" }, { loc: ["body", "max_query_chars"], msg: "min" }, { loc: [], msg: "sensitive_content_detected" }] };
    expect(denialReasons(err)).toEqual(["too_long", "min", "sensitive_content_detected"]);
    expect(denialReasons(null)).toEqual([]);
    expect(denialReasons({ reasons: ["egress_denied_secret", "too_long"], errors: [{ msg: "too_long" }] }))
      .toEqual(["egress_denied_secret", "too_long"]);
    expect(denialReasons({})).toEqual([]);
    expect(fieldErrorMap(err)).toEqual({ max_query_chars: ["too_long", "min"], _: ["sensitive_content_detected"] });
  });
});

describe("public knowledge tester", () => {
  it("validates and builds request bodies", () => {
    expect(validateQueryInput("", "")).toEqual(["category", "query"]);
    expect(validateQueryInput("standards", "how to x")).toEqual([]);
    expect(validateQueryInput("standards", "x".repeat(401))).toEqual(["query"]);
    expect(queryBody("standards", "  q  ")).toEqual({ category: "standards", query: "q" });
    expect(validateRetrieveInput("nope", "documentation")).toEqual(["url"]);
    expect(validateRetrieveInput("ftp://x.org/a", "documentation")).toEqual(["url"]);
    expect(validateRetrieveInput("https://docs.x.org/a", "other")).toEqual(["purpose"]);
    expect(validateRetrieveInput("https://docs.x.org/a", "code_reference")).toEqual([]);
    expect(retrieveBody(" https://docs.x.org/a ", "documentation")).toEqual({ url: "https://docs.x.org/a", purpose: "documentation" });
  });
  it("renders findings and code blocks as inert text and flags warnings", () => {
    expect(findingText("injection:ignore_previous")).toBe("injection:ignore_previous");
    expect(findingText({ code: "secret", message: "key found" })).toBe("secret: key found");
    expect(findingText({ a: 1 })).toBe('{"a":1}');
    expect(codeBlockText({ content: "x=1" })).toBe("x=1");
    expect(codeBlockText({ text: "y" })).toBe("y");
    expect(codeBlockText({ sha256: "abc" })).toBe("");
    expect(resultHasWarnings({})).toBe(false);
    expect(resultHasWarnings({ injection_flagged: true })).toBe(true);
    expect(resultHasWarnings({ secret_findings: [{}] })).toBe(true);
    expect([licenseDecisionTone("allow"), licenseDecisionTone("review"), licenseDecisionTone("reject"), licenseDecisionTone(null)]).toEqual(["success", "warning", "error", "neutral"]);
  });
});

describe("navigation and dictionary", () => {
  it("adds the page to the security group behind security.read, additively", () => {
    const g = NAV_GROUPS.find((x) => x.id === "security")!;
    const item = g.items.find((i) => i.id === "ai-governance")!;
    expect(item).toMatchObject({ href: "/enterprise/ai-governance", perm: "security.read", status: "live", labelKey: "AIG_nav" });
    expect(g.items.map((i) => i.id)).toEqual(expect.arrayContaining(["members", "audit", "soc", "noc"]));
    expect(filterNav(NAV_GROUPS, () => false).some((x) => x.items.some((i) => i.id === "ai-governance"))).toBe(false);
    expect(filterNav(NAV_GROUPS, (p) => p === "security.read").some((x) => x.items.some((i) => i.id === "ai-governance"))).toBe(true);
  });
  it("has identical non-empty AIG_ keys in both languages", () => {
    const keys = (l: "ar" | "en") => Object.keys(DICTS[l]).filter((k) => k.startsWith("AIG_")).sort();
    expect(keys("ar")).toEqual(keys("en"));
    expect(keys("en").length).toBeGreaterThan(100);
    for (const k of keys("en")) { expect(DICTS.en[k].trim(), k).not.toBe(""); expect(DICTS.ar[k].trim(), k).not.toBe(""); }
  });
});

describe("egress policy response shape (server contract)", () => {
  it("unwraps {policy: {...}} and keeps a bare policy", () => {
    const pol = { enabled: true, allowed_categories: ["official_docs"], max_query_chars: 120, allowed_providers: ["gemini"], allowed_url_hosts: [],
      private_terms: ["acme"], retrieval_enabled: false, retrieval_sources: [], version: 3 };
    expect(unwrapPolicyResponse({ organization_id: 1, policy: pol, external_egress_enabled: false })).toEqual(pol);
    expect(unwrapPolicyResponse(pol)).toEqual(pol);
    expect(unwrapPolicyResponse(null)).toBeNull();
    expect(draftFromPolicy(unwrapPolicyResponse({ policy: pol })).privateTerms).toBe("acme");
  });
  it("PUT carries expected_version from the loaded policy (0 when never configured)", () => {
    const d = draftFromPolicy(null);
    expect(buildPolicyPut(d, { version: 3 } as never).expected_version).toBe(3);
    expect(buildPolicyPut(d, null).expected_version).toBe(0);
  });
});

describe("tenant vs platform provider control", () => {
  it("the card button follows the TENANT state only and a global disable is only a read-only hint", () => {
    expect(tenantToggle({ tenant: { state: "enabled" } })).toBe("disable");
    expect(tenantToggle({ tenant: { state: "disabled" } })).toBe("enable");
    expect(tenantToggle({})).toBe("disable");
    expect(globallyDisabled({ global: { state: "disabled" } })).toBe(true);
    expect(globallyDisabled({ global: { state: "enabled" } })).toBe(false);
    expect(globallyDisabled({})).toBe(false);
  });
  it("requires a trimmed reason of 3..500 characters and sends nothing else", () => {
    expect(validReason("  ab ")).toBe(false);
    expect(validReason("abc")).toBe(true);
    expect(validReason("x".repeat(501))).toBe(false);
    expect(providerSwitchBody("  vendor review  ")).toEqual({ reason: "vendor review" });
  });
  it("has the scope and reason strings in both languages", () => {
    for (const l of ["ar", "en"] as const) for (const k of ["AIG_scopeGlobal", "AIG_scopeTenant", "AIG_globalDisabledNote", "AIG_effective", "AIG_reason", "AIG_reasonHint"]) expect(DICTS[l][k], `${l} ${k}`).toBeTruthy();
  });
});

describe("per-query confirmation of an external public-knowledge query", () => {
  const prep = (o: Partial<PreparedQuery> = {}): PreparedQuery => ({
    decision: "confirmation_required", transmitted: false, confirmation_id: "7b0a6c1e-2f3d-4a5b-8c9d-0e1f2a3b4c5d", expires_at: "2026-12-23T10:02:00Z", outbound_query: "How do I paginate?",
    category: "official_docs", destination: { provider: "gemini", model: "gemini-model", location: "external" }, leaves_local_environment: true, ...o,
  });
  const t0 = Date.parse("2026-12-23T10:00:00Z");
  it("is usable only for the exact prepared draft and before it expires", () => {
    const d = { category: "official_docs", query: "How do I paginate?" };
    expect(confirmationUsable(prep(), d, d, t0)).toBe(true);
    expect(confirmationUsable(prep(), d, { ...d, query: "How do I paginate?!" }, t0)).toBe(false);       // any edit invalidates
    expect(confirmationUsable(prep(), d, { ...d, category: "standards" }, t0)).toBe(false);
    expect(confirmationUsable(prep(), d, { ...d, query: "  How do I paginate?  " }, t0)).toBe(true);     // only trimming is normalised, as queryBody does
    expect(confirmationUsable(prep(), d, d, Date.parse("2026-12-23T10:02:00Z"))).toBe(false);          // expired
    expect(confirmationUsable(prep({ expires_at: "garbage" }), d, d, t0)).toBe(false);                  // unreadable expiry fails closed
    expect(confirmationUsable(null, d, d, t0)).toBe(false);
    expect(confirmationUsable(prep(), null, d, t0)).toBe(false);
    expect(draftKey(d)).toBe(draftKey({ category: "official_docs", query: "  How do I paginate? " }));
  });
  it("counts the remaining seconds and never goes negative", () => {
    expect(confirmSecondsLeft(prep(), t0)).toBe(120);
    expect(confirmSecondsLeft(prep(), t0 + 500_000)).toBe(0);
    expect(confirmSecondsLeft(null, t0)).toBeNull();
  });
  it("confirms exactly what the server showed: id, outbound query, provider and model", () => {
    expect(confirmBody(prep())).toEqual({ confirmation_id: "7b0a6c1e-2f3d-4a5b-8c9d-0e1f2a3b4c5d", query: "How do I paginate?", provider: "gemini", model: "gemini-model" });
  });
  it("treats an invalid confirmation as a denial, not as a permission problem", () => {
    expect(classifyGovProblem(403, "confirmation_invalid")).toBe("denied");
    expect(classifyGovProblem(403, "platform_operator_required")).toBe("forbidden");
  });
  it("has the confirmation strings in both languages", () => {
    for (const l of ["ar", "en"] as const) for (const k of ["AIG_tst_prepare", "AIG_tst_confirmTitle", "AIG_tst_outbound", "AIG_tst_destination", "AIG_tst_leavesNote", "AIG_tst_confirmSend", "AIG_tst_expiresIn", "AIG_tst_expired", "AIG_tst_singleUse"]) expect(DICTS[l][k], `${l} ${k}`).toBeTruthy();
  });
});
