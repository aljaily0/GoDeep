"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiProblemError } from "./api-client";
import type { Page } from "./types";

/**
 * Cursor-paginated list state. `fetchPage(cursor)` must be stable per set of filters (wrap in useCallback);
 * changing it resets and reloads the first page. Out-of-order responses are discarded.
 */
export function usePagedList<T>(fetchPage: (cursor: string | null) => Promise<Page<T>>, enabled = true) {
  const [items, setItems] = useState<T[]>([]);
  const [next, setNext] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<ApiProblemError | null>(null);
  const [loaded, setLoaded] = useState(false);
  const gen = useRef(0);

  const run = useCallback(async (cursor: string | null) => {
    const my = ++gen.current;
    setLoading(true); setError(null);
    try {
      const page = await fetchPage(cursor);
      if (my !== gen.current) return;
      setItems((prev) => (cursor ? [...prev, ...page.items] : page.items));
      setNext(page.next_cursor);
      setLoaded(true);
    } catch (e) {
      if (my !== gen.current) return;
      setError(e instanceof ApiProblemError ? e : new ApiProblemError(0, { title: "Error", detail: String(e) }));
    } finally {
      if (my === gen.current) setLoading(false);
    }
  }, [fetchPage]);

  useEffect(() => {
    if (!enabled) return;
    setItems([]); setNext(null); setLoaded(false);
    void run(null);
    return () => { gen.current++; };
  }, [run, enabled]);

  return {
    items, next, loading, error, loaded,
    reload: () => run(null),
    loadMore: () => { if (next && !loading) void run(next); },
    /** Optimistically replace one item (e.g. after a state transition returned the updated row). */
    replace: (pred: (x: T) => boolean, value: T) => setItems((xs) => xs.map((x) => (pred(x) ? value : x))),
  };
}
