import { describe, expect, it, vi } from "vitest";
import { ApiProblemError, buildQuery, createApiClient, fetchAllPages, newIdempotencyKey, orgPath } from "../api-client";
import { can } from "../permissions";

const json = (status: number, body: unknown, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", ...headers } });

describe("idempotency key", () => {
  it("matches the backend pattern and is unique", () => {
    const a = newIdempotencyKey(), b = newIdempotencyKey();
    expect(a).toMatch(/^[A-Za-z0-9._:-]{8,200}$/);
    expect(a).not.toBe(b);
  });
});

describe("api client", () => {
  it("sends bearer token, and Idempotency-Key only on idempotent POSTs", async () => {
    const f = vi.fn().mockImplementation(async () => json(201, { id: 1 }));
    const c = createApiClient({ baseUrl: "/x", getToken: () => "tok", fetchImpl: f as unknown as typeof fetch });
    await c.post("/a", { body: { n: 1 }, idempotent: true });
    await c.post("/b");
    await c.get("/c", { query: { limit: 5, cursor: null, status: "" } });
    const h1 = f.mock.calls[0][1].headers, h2 = f.mock.calls[1][1].headers;
    expect(h1.Authorization).toBe("Bearer tok");
    expect(h1["Idempotency-Key"]).toMatch(/^ui-/);
    expect(h1["Content-Type"]).toBe("application/json");
    expect(h2["Idempotency-Key"]).toBeUndefined();
    expect(f.mock.calls[2][0]).toBe("/x/c?limit=5");
  });

  it("uses a caller supplied key for retries", async () => {
    const f = vi.fn().mockResolvedValue(json(201, {}));
    const c = createApiClient({ getToken: () => null, fetchImpl: f as unknown as typeof fetch });
    await c.post("/a", { idempotencyKey: "retry-key-0001" });
    expect(f.mock.calls[0][1].headers["Idempotency-Key"]).toBe("retry-key-0001");
    expect(f.mock.calls[0][1].headers.Authorization).toBeUndefined();
  });

  it("parses RFC 9457 problem+json including correlation id and field errors", async () => {
    const body = { type: "urn:aurora:problem:validation_error", title: "Unprocessable Content", status: 422,
      detail: "Request validation failed", correlation_id: "cid-12345678", code: "validation_error",
      errors: [{ loc: ["body", "title"], msg: "too short", type: "string_too_short" }] };
    const f = vi.fn().mockResolvedValue(json(422, body, { "content-type": "application/problem+json" }));
    const c = createApiClient({ getToken: () => "t", fetchImpl: f as unknown as typeof fetch });
    const err = await c.get("/a").catch((e) => e);
    expect(err).toBeInstanceOf(ApiProblemError);
    expect(err).toMatchObject({ status: 422, title: "Unprocessable Content", code: "validation_error",
      correlationId: "cid-12345678", isProblemJson: true });
    expect((err as ApiProblemError).errors?.[0].msg).toBe("too short");
  });

  it("falls back to the header correlation id and tolerates non-JSON bodies", async () => {
    const f = vi.fn().mockResolvedValue(new Response("<html>bad gateway</html>", { status: 502, headers: { "X-Correlation-ID": "hdr-12345678" } }));
    const c = createApiClient({ getToken: () => "t", fetchImpl: f as unknown as typeof fetch });
    const err = await c.get("/a").catch((e) => e);
    expect(err).toMatchObject({ status: 502, correlationId: "hdr-12345678", isProblemJson: false });
  });

  it("calls onUnauthorized on 401 and maps network failures", async () => {
    const onUnauthorized = vi.fn();
    const f401 = vi.fn().mockResolvedValue(json(401, { detail: "no" }));
    await createApiClient({ getToken: () => "t", onUnauthorized, fetchImpl: f401 as unknown as typeof fetch }).get("/a").catch(() => 0);
    expect(onUnauthorized).toHaveBeenCalledOnce();
    const fNet = vi.fn().mockRejectedValue(new TypeError("fetch failed"));
    const err = await createApiClient({ getToken: () => "t", fetchImpl: fNet as unknown as typeof fetch }).get("/a").catch((e) => e);
    expect(err).toMatchObject({ status: 0, code: "network_error" });
  });
});

describe("helpers", () => {
  it("builds org paths and queries", () => {
    expect(orgPath(7, "/tasks")).toBe("/api/v1/organizations/7/tasks");
    expect(buildQuery({ a: 1, b: undefined, c: "x y" })).toBe("?a=1&c=x+y");
    expect(buildQuery({})).toBe("");
  });

  it("fetchAllPages follows next_cursor and caps pages", async () => {
    const pages: Record<string, { items: number[]; next_cursor: string | null }> = {
      start: { items: [3, 2], next_cursor: "c1" }, c1: { items: [1], next_cursor: null },
    };
    const calls: (string | null)[] = [];
    const r = await fetchAllPages<number>(async (cur) => { calls.push(cur); return pages[cur ?? "start"]; });
    expect(r).toEqual({ items: [3, 2, 1], truncated: false });
    expect(calls).toEqual([null, "c1"]);
    const capped = await fetchAllPages<number>(async () => ({ items: [1], next_cursor: "again" }), 3);
    expect(capped.items).toHaveLength(3);
    expect(capped.truncated).toBe(true);
  });

  it("permission mirror matches backend roles for key permissions", () => {
    expect(can("viewer", "tasks.create")).toBe(false);
    expect(can("operator", "tasks.approve")).toBe(false);
    expect(can("manager", "tasks.approve")).toBe(true);
    expect(can("manager", "agents.manage")).toBe(false);
    expect(can("admin", "agents.manage")).toBe(true);
    expect(can("viewer", "audit.read")).toBe(false);
    expect(can("manager", "audit.read")).toBe(true);
    expect(can("unknown", "tasks.read")).toBe(false);
    expect(can(undefined, "tasks.read")).toBe(false);
  });
});
