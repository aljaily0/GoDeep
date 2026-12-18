"use client";
import { useCallback, useState } from "react";
import { toProblem } from "./use-async";
import type { ApiProblemError } from "./api-client";

/** Busy + error state around one mutation at a time. `run` resolves to the result, or `undefined` when it failed (error is in `error`). */
export function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiProblemError | null>(null);
  const run = useCallback(async <T,>(fn: () => Promise<T>): Promise<T | undefined> => {
    setBusy(true); setError(null);
    try { return await fn(); } catch (e) { setError(toProblem(e)); return undefined; } finally { setBusy(false); }
  }, []);
  return { busy, error, run, clear: () => setError(null) };
}
