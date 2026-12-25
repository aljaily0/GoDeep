import { describe, expect, it } from "vitest";
import {
  EMPTY_DRAFT, buildPolicyPayload, buildPolicyPut, draftFromPolicy, egressPosture, egressView, isDirty, parseAiPolicy, parsePorts, parseUsage, policyErrorKey,
  validatePolicy,
} from "../ai-governance-logic";
import type { EgressPolicy, PolicyDraft } from "../ai-governance-logic";
import { VERIFY_TONE, verifyState } from "../audit-logic";
import { chooseSignInCompany, passwordProblemField, pickFirstCompany, pickSessionCompany } from "../auth-logic";
import { DICTS } from "../i18n";
import { GV_AR, GV_EN } from "../i18n-governance";
import { directoryCounts, memberActionBlock, memberRights, revokeBlock } from "../members-logic";
import { ROLE_FIXTURE } from "./role-fixture";

const canOf = (role: string) => { const s = new Set(ROLE_FIXTURE[role]); return (p: string) => s.has(p); };

const policy: EgressPolicy = {
  enabled: true, allowed_categories: ["official_docs"], max_query_chars: 200, allowed_providers: [], allowed_url_hosts: [], private_terms: [],
  retrieval_enabled: true, version: 3,
  retrieval_sources: [{ kind: "docs", host: "docs.example.org", path_prefixes: ["/a"], ports: [8443, 9000], license_hint: "Apache-2.0" }],
};
const withSource = (s: Partial<PolicyDraft["sources"][number]>): PolicyDraft => ({ ...EMPTY_DRAFT, sources: [{ kind: "docs", host: "docs.example.org", prefixes: "", ...s }] });

describe("D1: egress policy save keeps ports and license_hint", () => {
  it("round-trips the server values unchanged and is not dirty", () => {
    const d = draftFromPolicy(policy);
    expect(d.sources[0]).toMatchObject({ ports: "8443, 9000", licenseHint: "Apache-2.0" });
    expect(buildPolicyPut(d, policy).retrieval_sources).toEqual(policy.retrieval_sources);
    expect(isDirty(d, policy)).toBe(false);
  });
  it("sends the backend SourceIn fields exactly (empty = [] and null)", () => {
    const [s] = buildPolicyPayload(withSource({})).retrieval_sources;
    expect(s).toEqual({ kind: "docs", host: "docs.example.org", path_prefixes: [], ports: [], license_hint: null });
    expect(Object.keys(s).sort()).toEqual(["host", "kind", "license_hint", "path_prefixes", "ports"]);
    expect(buildPolicyPayload(withSource({ licenseHint: "  " })).retrieval_sources[0].license_hint).toBeNull();
  });
  it("editing only ports or license makes the form dirty", () => {
    const d = draftFromPolicy(policy);
    expect(isDirty({ ...d, sources: [{ ...d.sources[0], ports: "8443" }] }, policy)).toBe(true);
    expect(isDirty({ ...d, sources: [{ ...d.sources[0], licenseHint: "MIT" }] }, policy)).toBe(true);
  });
  it("parses and validates ports and license length like the server", () => {
    expect(parsePorts("80, 8443\n80 9000")).toEqual([80, 8443, 9000]);
    const codes = (d: PolicyDraft) => validatePolicy(d).map((e) => e.code);
    for (const ports of ["0", "65536", "abc", "-1", "1.5"]) expect(codes(withSource({ ports }))).toContain("sourcePort");
    expect(codes(withSource({ ports: "1,2,3,4,5,6,7,8,9,10,11" }))).toContain("sourcePortCount");
    expect(codes(withSource({ licenseHint: "x".repeat(61) }))).toContain("sourceLicense");
    expect(codes(withSource({ ports: "1, 65535", licenseHint: "x".repeat(60) }))).toEqual([]);
    for (const c of ["sourcePort", "sourcePortCount", "sourceLicense"] as const) { expect(DICTS.ar[policyErrorKey(c)]).toBeTruthy(); expect(DICTS.en[policyErrorKey(c)]).toBeTruthy(); }
  });
});

describe("D3: suspended memberships are never picked at sign-in", () => {
  const c = (id: number, status?: string) => ({ id, role: "viewer", status });
  it("picks the first active membership and counts the skipped ones", () => {
    expect(chooseSignInCompany([c(1, "suspended"), c(2, "active")])).toEqual({ kind: "ok", company: c(2, "active"), skipped: 1 });
    expect(pickFirstCompany([c(1, "suspended"), c(2, "active")])?.id).toBe(2);
  });
  it("reports all-suspended and no-company separately", () => {
    expect(chooseSignInCompany([c(1, "suspended"), c(2, "suspended")])).toEqual({ kind: "suspended", count: 2 });
    expect(pickFirstCompany([c(1, "suspended")])).toBeNull();
    expect(chooseSignInCompany([])).toEqual({ kind: "none" });
    expect(chooseSignInCompany(undefined)).toEqual({ kind: "none" });
  });
  it("treats an unknown status as unusable and a missing one as before", () => {
    expect(pickFirstCompany([c(1, "invited")])).toBeNull();
    expect(pickFirstCompany([c(1)])?.id).toBe(1);
  });
  it("focuses the field the password problem belongs to", () => {
    expect(passwordProblemField("short")).toBe("password");
    expect(passwordProblemField("mismatch")).toBe("confirm");
  });
});

describe("audit integrity status", () => {
  const ok = { valid: true, checked: 4, first_invalid_seq: null };
  it("is intact only on an explicit valid answer", () => {
    expect(verifyState(false, null, null)).toBe("idle");
    expect(verifyState(true, ok, null)).toBe("busy");
    expect(verifyState(false, ok, null)).toBe("intact");
    expect(verifyState(false, { ...ok, valid: false, first_invalid_seq: 2 }, null)).toBe("broken");
    expect(verifyState(false, null, new Error("x"))).toBe("failed");
    expect(VERIFY_TONE.failed).not.toBe("success");
    expect(VERIFY_TONE.idle).not.toBe("success");
  });
});

describe("why can't I", () => {
  it("names the reason a member action is not offered", () => {
    expect(memberActionBlock(canOf("owner"), 1, { user_id: 1, role: "owner" })).toBe("self");
    expect(memberActionBlock(canOf("admin"), 1, { user_id: 2, role: "owner" })).toBe("owner");
    expect(memberActionBlock(canOf("admin"), 1, { user_id: 2, role: "viewer" })).toBe("permission");
    expect(memberActionBlock((p) => p === "members.suspend", 1, { user_id: 2, role: "viewer" })).toBeNull();
  });
  it("names the reason an invitation cannot be revoked", () => {
    expect(revokeBlock(canOf("viewer"), { role: "viewer", status: "pending" })).toBe("permission");
    expect(revokeBlock(canOf("admin"), { role: "admin", status: "pending" })).toBe("admin_permission");
    expect(revokeBlock(canOf("owner"), { role: "viewer", status: "expired" })).toBe("not_pending");
    expect(revokeBlock(canOf("admin"), { role: "viewer", status: "pending" })).toBeNull();
  });
  it("lists rights from the permission list and fails closed", () => {
    expect(memberRights(() => false).every((r) => !r.allowed)).toBe(true);
    expect(memberRights(canOf("admin")).map((r) => r.allowed)).toEqual([true, false, false]);
    for (const r of memberRights(() => false)) expect(DICTS.en[`GV_right_${r.id}`]).toBeTruthy();
  });
  it("counts the directory without inventing pending invitations", () => {
    const m = (status: string) => ({ user_id: 1, email: "a@b.co", full_name: "", role: "viewer", is_active: true, status });
    expect(directoryCounts([m("active"), m("suspended")], null)).toEqual({ total: 2, active: 1, suspended: 1, pending: null });
  });
});

describe("AI console posture and read-only views", () => {
  it("is never open unless the server says both switches are on", () => {
    expect(egressPosture(false, true)).toBe("blocked_platform");
    expect(egressPosture(true, false)).toBe("blocked_policy");
    expect(egressPosture(undefined, true)).toBe("unknown");
    expect(egressPosture(true, undefined)).toBe("unknown");
    expect(egressPosture(true, true)).toBe("enabled");
    expect(egressView(null)).toEqual({ policy: null, platformOn: undefined });
    expect(egressView({ policy: { enabled: false }, external_egress_enabled: false }).platformOn).toBe(false);
  });
  it("parses the AI policy and rejects other shapes", () => {
    expect(parseAiPolicy(null)).toBeNull();
    expect(parseAiPolicy({ policy: {} })).toBeNull();
    expect(parseAiPolicy({ configured: false, version: 0, policy: { external_enabled: false, budgets: { a: null, b: 5 } } }))
      .toMatchObject({ configured: false, externalEnabled: false, providers: [], budgets: [{ key: "b", value: 5 }] });
  });
  it("sums usage totals from the server", () => {
    expect(parseUsage({})).toBeNull();
    const row = { period: "2026-12", provider: "local", model: "m", purpose: "p", requests: 3, succeeded: 2, denied: 1, failed: 0, input_tokens: 10, output_tokens: 5, cost_estimated: 0.5 };
    expect(parseUsage({ totals: [row, row] })).toMatchObject({ requests: 6, denied: 2, tokens: 30, cost: 1 });
    expect(parseUsage({ totals: [] })).toMatchObject({ requests: 0, cost: 0 });
  });
  it("GV dictionaries carry the same keys and prefix", () => {
    expect(Object.keys(GV_AR).sort()).toEqual(Object.keys(GV_EN).sort());
    expect(Object.keys(GV_AR).every((k) => k.startsWith("GV_"))).toBe(true);
    expect(Object.values({ ...GV_AR, ...GV_EN }).every((v) => v.trim().length > 0)).toBe(true);
  });
});

describe("D3 restored session never auto-picks a suspended membership", () => {
  const A = { id: 1, status: "active" }, S = { id: 2, status: "suspended" }, N = { id: 3 };
  it("keeps the saved company when it is selectable", () => {
    expect(pickSessionCompany([A, N], "3")).toBe(N);
  });
  it("skips a saved company that is now suspended", () => {
    expect(pickSessionCompany([S, A], "2")).toBe(A);
  });
  it("picks the first selectable company when nothing is saved", () => {
    expect(pickSessionCompany([S, N, A], "")).toBe(N);
  });
  it("falls back to the first membership only when all are suspended (backend denies)", () => {
    expect(pickSessionCompany([S], "2")).toBe(S);
    expect(pickSessionCompany([], "")).toBeNull();
  });
});
