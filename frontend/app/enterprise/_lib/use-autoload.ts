"use client";
import { useEffect } from "react";

/**
 * A queue or board is only trustworthy when it holds everything: keep fetching the next page (one at a time) until the list is
 * exhausted or `cap` items are loaded. Uses the existing cursor pagination; no new endpoint or parameter.
 */
export function useAutoLoad(list: { items: unknown[]; next: string | null; loading: boolean; error: unknown; loaded: boolean; loadMore: () => void }, cap: number) {
  useEffect(() => {
    if (list.loaded && list.next && !list.loading && !list.error && list.items.length < cap) list.loadMore();
  }, [list, cap]);
}
