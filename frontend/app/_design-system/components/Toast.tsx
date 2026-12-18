"use client";
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { Icon } from "./Icon";
import { TOAST_MS, addToast, removeToast } from "./toast-logic";
import type { ToastItem, ToastTone } from "./toast-logic";

interface ToastApi { push: (tone: ToastTone, text: string) => void }
const Ctx = createContext<ToastApi>({ push: () => undefined });

/** Transient feedback for completed actions. Errors that need a decision stay inline (ProblemAlert); toasts never replace them. */
export function useToast(): ToastApi { return useContext(Ctx); }

export function ToastProvider({ children, dismissLabel, regionLabel }: { children: ReactNode; dismissLabel: string; regionLabel: string }) {
  const [items, setItems] = useState<ToastItem[]>([]);
  const seq = useRef(0);
  const timers = useRef(new Map<number, ReturnType<typeof setTimeout>>());
  const dismiss = useCallback((id: number) => {
    const tm = timers.current.get(id); if (tm) { clearTimeout(tm); timers.current.delete(id); }
    setItems((l) => removeToast(l, id));
  }, []);
  const push = useCallback((tone: ToastTone, text: string) => {
    const id = ++seq.current;
    setItems((l) => addToast(l, { id, tone, text }));
    timers.current.set(id, setTimeout(() => dismiss(id), TOAST_MS[tone]));
  }, [dismiss]);
  useEffect(() => { const m = timers.current; return () => { m.forEach(clearTimeout); m.clear(); }; }, []);
  const api = useMemo(() => ({ push }), [push]);
  return (
    <Ctx.Provider value={api}>
      {children}
      <div className="au-toasts" role="region" aria-label={regionLabel} aria-live="polite">
        {items.map((t) => (
          <div key={t.id} className={`au-toast au-toast--${t.tone}`} role={t.tone === "error" ? "alert" : "status"}>
            <Icon name={t.tone === "error" ? "alert" : t.tone === "success" ? "check" : "info"} />
            <span className="au-toast-text">{t.text}</span>
            <button type="button" className="au-icon-btn" aria-label={dismissLabel} title={dismissLabel} onClick={() => dismiss(t.id)}><Icon name="close" size={14} /></button>
          </div>
        ))}
      </div>
    </Ctx.Provider>
  );
}
