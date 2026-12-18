"use client";
import { useCallback, useEffect, useState } from "react";
import { ApiProblemError } from "./api-client";
import { useSession } from "./session";
import type { HealthLive, HealthReady, NotificationList } from "./types";

export type HealthState = "checking" | "ok" | "degraded" | "down";

/**
 * Polls the real unauthenticated probes /health (liveness) and /health/ready (DB readiness) every `everyMs`.
 * ok = both succeed; degraded = API answers but readiness fails (503); down = API unreachable.
 */
export function useHealth(everyMs = 60_000) {
  const { client } = useSession();
  const [state, setState] = useState<HealthState>("checking");
  const [live, setLive] = useState<HealthLive | null>(null);
  const [ready, setReady] = useState<HealthReady | null>(null);
  const check = useCallback(async () => {
    let l: HealthLive | null = null, r: HealthReady | null = null, netDown = false;
    try { l = await client.get<HealthLive>("/health"); } catch (e) { netDown = !(e instanceof ApiProblemError) || e.status === 0 || e.status >= 502; }
    try { r = await client.get<HealthReady>("/health/ready"); } catch (e) { if (e instanceof ApiProblemError && (e.status === 0 || e.status >= 502)) netDown = true; }
    setLive(l); setReady(r);
    setState(netDown || (!l && !r) ? "down" : l && r ? "ok" : "degraded");
  }, [client]);
  useEffect(() => {
    void check();
    const id = window.setInterval(() => { if (document.visibilityState === "visible") void check(); }, everyMs);
    return () => window.clearInterval(id);
  }, [check, everyMs]);
  return { state, live, ready, recheck: check };
}

/** The caller's notifications (real endpoint, any member). Loaded when the user is ready and refreshed on demand. */
export function useNotifications(enabled: boolean) {
  const { client, orgId } = useSession();
  const [data, setData] = useState<NotificationList | null>(null);
  const [error, setError] = useState<ApiProblemError | null>(null);
  const [loading, setLoading] = useState(false);
  const load = useCallback(async () => {
    if (orgId === null) return;
    setLoading(true); setError(null);
    try { setData(await client.get<NotificationList>(`/api/companies/${orgId}/notifications`, { query: { limit: 20 } })); }
    catch (e) { setError(e instanceof ApiProblemError ? e : new ApiProblemError(0, { title: "Error" })); }
    finally { setLoading(false); }
  }, [client, orgId]);
  useEffect(() => { if (enabled) void load(); }, [enabled, load]);
  const unread = data ? data.items.filter((n) => !n.is_read).length : 0;
  return { data, error, loading, unread, reload: load };
}
