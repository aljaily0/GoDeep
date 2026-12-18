"use client";
import { useRef } from "react";
import { newIdempotencyKey } from "./api-client";

/**
 * Same rule the original forms used: one Idempotency-Key per logical submission. The key is kept after a failure so a retry of
 * the same body is idempotent, and rotated when the body changes or after a success (`reset`). It lives in the page component
 * (not inside the drawer) so closing and reopening the drawer between a failure and the retry does not change the key.
 */
export function useIdempotencyKey() {
  const key = useRef<string | null>(null);
  const sig = useRef("");
  return {
    keyFor(body: unknown): string {
      const s = JSON.stringify(body);
      if (!key.current || sig.current !== s) { key.current = newIdempotencyKey(); sig.current = s; }
      return key.current;
    },
    reset() { key.current = null; },
  };
}
