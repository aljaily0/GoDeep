import { describe, expect, it } from "vitest";
import { oidcCodeFromHash, parseOidcConfig } from "../auth-logic";
import { DICTS } from "../i18n";

describe("SSO sign-in logic", () => {
  it("shows SSO only when the backend explicitly says enabled", () => {
    expect(parseOidcConfig({ enabled: true, display_name: " Corp " })).toEqual({ enabled: true, displayName: "Corp" });
    expect(parseOidcConfig({ enabled: false, display_name: null })).toEqual({ enabled: false, displayName: null });
    for (const bad of [null, undefined, "x", 1, [], {}, { enabled: "true" }, { enabled: 1 }]) expect(parseOidcConfig(bad).enabled).toBe(false);
    expect(parseOidcConfig({ enabled: true, display_name: "x".repeat(200) }).displayName?.length).toBe(60);
  });
  it("reads the one-time code from the fragment only", () => {
    expect(oidcCodeFromHash("#code=abcDEF123_-xyz")).toBe("abcDEF123_-xyz");
    expect(oidcCodeFromHash("code=abcDEF123_-xyz")).toBe("abcDEF123_-xyz");
    expect(oidcCodeFromHash("")).toBe("");
    expect(oidcCodeFromHash("#code=short")).toBe("");
    expect(oidcCodeFromHash("#code=<script>alert(1)</script>")).toBe("");
    expect(oidcCodeFromHash("#other=abcDEF123_-xyz")).toBe("");
  });
  it("has ar and en strings for the SSO screens", () => {
    for (const k of ["auth_sso", "auth_ssoOr", "auth_ssoCompleting", "auth_ssoFailed"]) {
      expect(DICTS.ar[k]).toBeTruthy(); expect(DICTS.en[k]).toBeTruthy();
    }
  });
});
