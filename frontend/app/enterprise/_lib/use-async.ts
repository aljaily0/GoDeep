"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiProblemError } from "./api-client";

export type AsyncState<T> =
  | { status: "idle" | "loading"; data: T | null; error: null }
  | { status: "ready"; data: T; error: null }
  | { status: "error"; data: T | null; error: ApiProblemError };

export function toProblem(e: unknown): ApiProblemError {
  return e instanceof ApiProblemError ? e : new ApiProblemError(0, { title: "Error", detail: String(e) });
}

/**
 * Runs `fn` when `enabled` and whenever `fn` identity changes (wrap in useCallback). Stale responses are dropped.
 * `reload()` re-runs it; previously loaded data is kept while reloading or after a failed reload.
 */
export function useAsync<T>(fn: () => Promise<T>, enabled = true) {
  const [state, setState] = useState<AsyncState<T>>({ status: enabled ? "loading" : "idle", data: null, error: null });
  const gen = useRef(0);
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null);
  const run = useCallback(async () => {
    const my = ++gen.current;
    setState((s) => ({ status: "loading", data: s.data, error: null }));
    try {
      const data = await fn();
      if (my !== gen.current) return;
      setState({ status: "ready", data, error: null }); setUpdatedAt(new Date());
    } catch (e) {
      if (my !== gen.current) return;
      setState((s) => ({ status: "error", data: s.data, error: toProblem(e) }));
    }
  }, [fn]);
  useEffect(() => {
    if (!enabled) { setState({ status: "idle", data: null, error: null }); return; }
    void run();
    return () => { gen.current++; };
  }, [run, enabled]);
  return { ...state, reload: run, updatedAt };
}
