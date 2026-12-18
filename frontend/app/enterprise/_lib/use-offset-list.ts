"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiProblemError } from "./api-client";

/** Response shape of the classic list endpoints (limit/offset pagination). Extra fields (e.g. totals_by_currency) are kept as `meta`. */
export interface OffsetPage<T> { items: T[]; total: number; limit?: number; offset?: number }

/**
 * Offset-paginated list state for the classic /api/companies/{id}/... list endpoints.
 * `fetchPage(offset)` must be stable per set of filters (wrap in useCallback); changing it resets and reloads from offset 0.
 * With `auto`, the following pages are fetched one at a time until everything is loaded or `cap` items are held, so boards and
 * portfolios are complete; without it, `loadMore()` fetches one more page. Out-of-order responses are discarded and `reload()`
 * keeps the rows on screen until the first page of the new response arrives.
 */
export function useOffsetList<T, P extends OffsetPage<T> = OffsetPage<T>>(fetchPage: (offset: number) => Promise<P>, enabled: boolean, opts: { auto: boolean; cap: number }) {
  const [items, setItems] = useState<T[]>([]);
  const [total, setTotal] = useState(0);
  const [meta, setMeta] = useState<P | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<ApiProblemError | null>(null);
  const [loaded, setLoaded] = useState(false);
  const gen = useRef(0);

  const run = useCallback(async (offset: number) => {
    const my = ++gen.current;
    setLoading(true); setError(null);
    try {
      const page = await fetchPage(offset);
      if (my !== gen.current) return;
      setItems((prev) => (offset === 0 ? page.items : [...prev, ...page.items]));
      setTotal(Number(page.total ?? page.items.length)); setMeta(page); setLoaded(true);
    } catch (e) {
      if (my !== gen.current) return;
      setError(e instanceof ApiProblemError ? e : new ApiProblemError(0, { title: "Error", detail: String(e) }));
    } finally {
      if (my === gen.current) setLoading(false);
    }
  }, [fetchPage]);

  useEffect(() => {
    if (!enabled) return;
    setItems([]); setTotal(0); setMeta(null); setLoaded(false);
    void run(0);
    return () => { gen.current++; };
  }, [run, enabled]);

  const more = items.length < total && items.length < opts.cap;
  useEffect(() => {
    if (opts.auto && loaded && more && !loading && !error) void run(items.length);
  }, [opts.auto, loaded, more, loading, error, items.length, run]);

  return {
    items, total, meta, loading, error, loaded, more,
    capped: items.length >= opts.cap && items.length < total,
    reload: () => run(0),
    loadMore: () => { if (more && !loading) void run(items.length); },
    replace: (pred: (x: T) => boolean, value: T) => setItems((xs) => xs.map((x) => (pred(x) ? value : x))),
  };
}
