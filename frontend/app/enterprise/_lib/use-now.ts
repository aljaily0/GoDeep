"use client";
import { useEffect, useState } from "react";

/** Current time, refreshed every `ms` (default 60 s) so ages and "expired" states stay honest on a long-lived page. */
export function useNow(ms = 60000): Date {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => { const id = setInterval(() => setNow(new Date()), ms); return () => clearInterval(id); }, [ms]);
  return now;
}
