"use client";
import { useCallback, useSyncExternalStore } from "react";
import { LIGHT_QUERY, THEME_STORAGE_KEY, applyTheme, readPreference, resolveTheme, toggleTheme, writePreference } from "./theme";
import type { PreferenceStorage, ThemePreference } from "./theme";

const listeners = new Set<() => void>();
/** Current choice, kept in memory so it still works when storage is blocked. */
let current: ThemePreference | null = null;

function storage(): PreferenceStorage | undefined {
  try { return window.localStorage; } catch { return undefined; }
}
const getPreference = () => (current ??= readPreference(storage()));
const getSystemLight = () => window.matchMedia(LIGHT_QUERY).matches;

function subscribe(notify: () => void) {
  listeners.add(notify);
  const media = window.matchMedia(LIGHT_QUERY);
  const onStorage = (e: StorageEvent) => {
    if (e.key !== null && e.key !== THEME_STORAGE_KEY) return;
    current = readPreference(storage());
    applyTheme(current, document.documentElement);
    notify();
  };
  media.addEventListener("change", notify);
  window.addEventListener("storage", onStorage);
  return () => { listeners.delete(notify); media.removeEventListener("change", notify); window.removeEventListener("storage", onStorage); };
}

/** Theme state shared by every consumer on the page. The server render reports "system" / dark. */
export function useTheme() {
  const preference = useSyncExternalStore<ThemePreference>(subscribe, getPreference, () => "system");
  const systemLight = useSyncExternalStore(subscribe, getSystemLight, () => false);
  const setPreference = useCallback((next: ThemePreference) => {
    current = next;
    writePreference(next, storage());
    applyTheme(next, document.documentElement);
    listeners.forEach((l) => l());
  }, []);
  const toggle = useCallback(() => setPreference(toggleTheme(getPreference(), getSystemLight())), [setPreference]);
  return { preference, theme: resolveTheme(preference, systemLight), setPreference, toggle };
}
