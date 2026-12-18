import { describe, expect, it } from "vitest";
import { DICTS } from "../i18n";
import { NAV_GROUPS, filterNav } from "../nav";
import {
  ACCEPT_PATH, acceptLink, canChangeStatus, canRevoke, checkInvite, classifyAcceptFailure, inviteBody, inviteRoleOptions, memberFailureKey,
  parseAccepted, parseInvitationCreated, parseInvitations, parseMembers, stripFragment, tokenFromHash, validToken,
} from "../members-logic";
import { ROLE_FIXTURE } from "./role-fixture";

const canOf = (role: string, extra: string[] = []) => { const s = new Set([...ROLE_FIXTURE[role], ...extra]); return (p: string) => s.has(p); };
const TOKEN = "A".repeat(20) + "b-_" + "9".repeat(21); // 44 chars, token_urlsafe alphabet

describe("invite role options follow the permission list", () => {
  it("owner may grant admin, manager, operator, viewer (never owner)", () => {
    expect(inviteRoleOptions(canOf("owner"))).toEqual(["viewer", "operator", "manager", "admin"]);
  });
  it("admin has members.manage but not members.manage_admin: no admin role", () => {
    expect(inviteRoleOptions(canOf("admin"))).toEqual(["viewer", "operator", "manager"]);
  });
  it("manager/operator/viewer cannot invite at all; fail closed with no permissions", () => {
    for (const r of ["manager", "operator", "viewer"]) expect(inviteRoleOptions(canOf(r))).toEqual([]);
    expect(inviteRoleOptions(() => false)).toEqual([]);
  });
  it("never offers owner", () => { expect(inviteRoleOptions(() => true)).not.toContain("owner"); });
});

describe("invite validation and body", () => {
  const roles = ["viewer", "manager"];
  it("checks email and role", () => {
    expect(checkInvite("", "viewer", roles)).toBe("email_empty");
    expect(checkInvite("not-an-email", "viewer", roles)).toBe("email_invalid");
    expect(checkInvite("a@b.co", "admin", roles)).toBe("role_not_allowed");
    expect(checkInvite("a@b.co", "owner", roles)).toBe("role_not_allowed");
    expect(checkInvite(" a@b.co ", "manager", roles)).toBe("ok");
  });
  it("normalises the body and clamps the expiry to the backend range 1..720", () => {
    expect(inviteBody(" A@B.Co ", "viewer", 168)).toEqual({ email: "a@b.co", role: "viewer", expires_in_hours: 168 });
    expect(inviteBody("a@b.co", "viewer", 0).expires_in_hours).toBe(1);
    expect(inviteBody("a@b.co", "viewer", 5000).expires_in_hours).toBe(720);
    expect(inviteBody("a@b.co", "viewer", NaN).expires_in_hours).toBe(168);
  });
});

describe("row-level actions", () => {
  it("suspend needs members.suspend, never self, never owner", () => {
    const owner = canOf("owner", ["members.suspend"]);
    expect(canChangeStatus(owner, 1, { user_id: 2, role: "manager" })).toBe(true);
    expect(canChangeStatus(owner, 1, { user_id: 1, role: "admin" })).toBe(false);
    expect(canChangeStatus(owner, 1, { user_id: 3, role: "owner" })).toBe(false);
    expect(canChangeStatus(canOf("admin"), 1, { user_id: 2, role: "viewer" })).toBe(false);
  });
  it("revoke needs members.manage; admin invitations also members.manage_admin; only pending", () => {
    expect(canRevoke(canOf("admin"), { role: "viewer", status: "pending" })).toBe(true);
    expect(canRevoke(canOf("admin"), { role: "admin", status: "pending" })).toBe(false);
    expect(canRevoke(canOf("owner"), { role: "admin", status: "pending" })).toBe(true);
    expect(canRevoke(canOf("owner"), { role: "viewer", status: "expired" })).toBe(false);
    expect(canRevoke(canOf("manager"), { role: "viewer", status: "pending" })).toBe(false);
  });
});

describe("token in the URL fragment", () => {
  it("reads token from the fragment only", () => {
    expect(tokenFromHash(`#token=${TOKEN}`)).toBe(TOKEN);
    expect(tokenFromHash(`token=${TOKEN}`)).toBe(TOKEN);
    expect(tokenFromHash(`#a=1&token=${TOKEN}`)).toBe(TOKEN);
  });
  it("rejects missing, short, long or malformed tokens", () => {
    expect(tokenFromHash("")).toBeNull();
    expect(tokenFromHash("#")).toBeNull();
    expect(tokenFromHash("#token=")).toBeNull();
    expect(tokenFromHash("#token=short")).toBeNull();
    expect(tokenFromHash(`#token=${"a".repeat(201)}`)).toBeNull();
    expect(tokenFromHash(`#token=${"a".repeat(31)} x`)).toBeNull();
    expect(tokenFromHash(`#other=${TOKEN}`)).toBeNull();
    expect(validToken("a".repeat(32))).toBe(true);
    expect(validToken("a".repeat(31))).toBe(false);
  });
  it("builds a link with the token after # and strips it back to the plain path", () => {
    const link = acceptLink("http://localhost:3000/", TOKEN);
    expect(link).toBe(`http://localhost:3000${ACCEPT_PATH}#token=${TOKEN}`);
    expect(link.split("#")[0]).not.toContain(TOKEN);
    expect(tokenFromHash(new URL(link).hash)).toBe(TOKEN);
    expect(stripFragment("/invitations/accept", "")).toBe("/invitations/accept");
    expect(stripFragment("/invitations/accept", "?x=1")).not.toContain("#");
  });
});

describe("error mapping", () => {
  it("maps accept statuses (404 mismatch/unknown, 410 gone, 409 member, 401, 422)", () => {
    expect(classifyAcceptFailure(404)).toBe("not_found");
    expect(classifyAcceptFailure(410)).toBe("gone");
    expect(classifyAcceptFailure(409)).toBe("conflict");
    expect(classifyAcceptFailure(401)).toBe("unauthorized");
    expect(classifyAcceptFailure(403)).toBe("forbidden");
    expect(classifyAcceptFailure(422)).toBe("invalid");
    expect(classifyAcceptFailure(0)).toBe("network");
    expect(classifyAcceptFailure(503)).toBe("service");
    expect(classifyAcceptFailure(418)).toBe("other");
  });
  it("every accept failure and member failure has an ar and en message", () => {
    for (const k of ["not_found", "gone", "conflict", "unauthorized", "forbidden", "invalid", "service", "network", "other"])
      for (const l of ["ar", "en"] as const) expect(DICTS[l][`mb_ac_err_${k}`], `${l}:${k}`).toBeTruthy();
    for (const s of [403, 404, 409, 422]) { const k = memberFailureKey(s)!; expect(DICTS.ar[k]).toBeTruthy(); expect(DICTS.en[k]).toBeTruthy(); }
    expect(memberFailureKey(500)).toBeNull();
  });
  it("mb_ dictionaries have identical keys in ar and en", () => {
    const keys = (l: "ar" | "en") => Object.keys(DICTS[l]).filter((k) => k.startsWith("mb_") || k === "nav_members").sort();
    expect(keys("ar")).toEqual(keys("en"));
  });
});

describe("response parsing", () => {
  it("parses members, invitations, created invitation (token required) and accepted result", () => {
    expect(parseMembers([{ user_id: 1, email: "a@b.co", full_name: "A", role: "owner", is_active: true, status: "active" }])).toHaveLength(1);
    expect(parseMembers({})).toBeNull();
    expect(parseMembers([{ user_id: "1" }])).toBeNull();
    const inv = { id: 3, email: "x@y.co", role: "viewer", status: "pending", invited_by: 1, expires_at: "2030-01-01T00:00:00+00:00", created_at: "2029-01-01T00:00:00+00:00" };
    expect(parseInvitations([inv])![0].id).toBe(3);
    expect(parseInvitations(null)).toBeNull();
    expect(parseInvitationCreated({ ...inv, token: TOKEN })!.token).toBe(TOKEN);
    expect(parseInvitationCreated(inv)).toBeNull();
    expect(parseAccepted({ company_id: 4, role: "viewer", status: "accepted" })).toEqual({ company_id: 4, role: "viewer" });
    expect(parseAccepted({ company_id: 4, role: "viewer" })).toBeNull();
  });
});

describe("navigation", () => {
  it("members item appears only with members.read", () => {
    const ids = (c: (p: string) => boolean) => filterNav(NAV_GROUPS, c).flatMap((g) => g.items.map((i) => i.id));
    expect(ids(canOf("manager"))).toContain("members");
    expect(ids(canOf("owner"))).toContain("members");
    expect(ids(canOf("operator"))).not.toContain("members");
    expect(ids(canOf("viewer"))).not.toContain("members");
  });
});
