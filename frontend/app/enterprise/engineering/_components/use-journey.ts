"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiProblemError, orgPath } from "../../_lib/api-client";
import { eventsQuery, hasMoreEvents, isStale, lastSeq, mergeEvents, nextPollDelayMs, pollSeconds, shouldPoll } from "../../_lib/engineering-logic";
import type { Journey, TaskEvent } from "../../_lib/engineering-logic";
import { useSession } from "../../_lib/session";
import { toProblem } from "../../_lib/use-async";

/** Tab visibility as state; a hidden tab pauses polling and a return to the tab triggers `onShow`. */
function useVisible(onShow: () => void): boolean {
  const [visible, setVisible] = useState(true);
  const cb = useRef(onShow); cb.current = onShow;
  useEffect(() => {
    const h = () => { const v = document.visibilityState !== "hidden"; setVisible(v); if (v) cb.current(); };
    h();
    document.addEventListener("visibilitychange", h);
    return () => document.removeEventListener("visibilitychange", h);
  }, []);
  return visible;
}

/**
 * Journey of one task: loads it, then re-fetches every `stale_after_seconds` while the stage is non-terminal and the tab is visible.
 * The stage and actions are only ever what the backend returned; nothing here derives state.
 */
export function useJourney(taskId: number) {
  const { client, orgId } = useSession();
  const [journey, setJourney] = useState<Journey | null>(null);
  const [error, setError] = useState<ApiProblemError | null>(null);
  const [loading, setLoading] = useState(true);
  const [lastOk, setLastOk] = useState<number | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const gen = useRef(0);
  const failures = useRef(0);

  const refresh = useCallback(async (): Promise<boolean> => {
    if (orgId === null) return false;
    const my = ++gen.current;
    setLoading(true);
    try {
      const j = await client.get<Journey>(orgPath(orgId, `/engineering/tasks/${taskId}/journey`));
      if (my !== gen.current) return false;
      failures.current = 0;
      setJourney(j); setError(null); setLastOk(Date.now()); setNow(Date.now());
      return true;
    } catch (e) {
      if (my !== gen.current) return false;
      failures.current += 1;
      setError(toProblem(e));
      return false;
    } finally {
      if (my === gen.current) setLoading(false);
    }
  }, [client, orgId, taskId]);

  // Reset when the task or company changes, then load.
  useEffect(() => {
    setJourney(null); setError(null); setLastOk(null); failures.current = 0; setLoading(true);
    void refresh();
    return () => { gen.current++; };
  }, [refresh]);

  const visible = useVisible(() => { if (journey) void refresh(); });
  const stage = journey?.stage ?? null;
  const intervalS = pollSeconds(journey);
  const polling = shouldPoll({ stage, visible, loaded: journey !== null });

  useEffect(() => {
    if (!polling) return;
    let timer: ReturnType<typeof setTimeout>;
    let stopped = false;
    const loop = () => {
      timer = setTimeout(async () => {
        await refresh();
        if (!stopped) loop();
      }, nextPollDelayMs(intervalS, failures.current));
    };
    loop();
    return () => { stopped = true; clearTimeout(timer); };
  }, [polling, intervalS, refresh]);

  // Clock for the staleness indicator (only while there is something to keep fresh).
  useEffect(() => {
    if (!polling) return;
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [polling]);

  const stale = isStale(lastOk, now, intervalS, stage);
  const ageSeconds = lastOk === null ? 0 : Math.max(0, Math.round((now - lastOk) / 1000));
  return { journey, error, loading, lastOk, stale, ageSeconds, intervalS, polling, visible, refresh };
}

interface EventsPage { items: TaskEvent[]; next_after_seq?: number | null }

/**
 * Timeline events: fetched incrementally by `after_seq` (de-duplicated and ordered by seq). Re-runs whenever `tick` changes
 * (the journey refresh time), so the history follows the journey poll while its tab is open.
 */
export function useEvents(taskId: number, enabled: boolean, tick: number | null) {
  const { client, orgId } = useSession();
  const [events, setEvents] = useState<TaskEvent[]>([]);
  const [error, setError] = useState<ApiProblemError | null>(null);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const seen = useRef<TaskEvent[]>([]);
  const gen = useRef(0);

  useEffect(() => { seen.current = []; setEvents([]); setLoaded(false); setError(null); }, [taskId, orgId]);

  const load = useCallback(async () => {
    if (orgId === null) return;
    const my = ++gen.current;
    setLoading(true);
    try {
      let pages = 0;
      for (;;) {
        const after = lastSeq(seen.current);
        const page = await client.get<EventsPage>(orgPath(orgId, `/tasks/${taskId}/events`), { query: eventsQuery(after) });
        if (my !== gen.current) return;
        const items = Array.isArray(page.items) ? page.items : [];
        seen.current = mergeEvents(seen.current, items);
        pages += 1;
        if (!hasMoreEvents(items.length, lastSeq(seen.current) > after, pages)) break;
      }
      setEvents(seen.current); setError(null); setLoaded(true);
    } catch (e) {
      if (my !== gen.current) return;
      setError(toProblem(e));
    } finally {
      if (my === gen.current) setLoading(false);
    }
  }, [client, orgId, taskId]);

  useEffect(() => {
    if (!enabled) return;
    void load();
    return () => { gen.current++; };
  }, [enabled, tick, load]);

  return { events, error, loading, loaded, reload: load };
}
