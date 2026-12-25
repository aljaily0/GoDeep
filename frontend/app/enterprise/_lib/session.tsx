"use client";
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { ApiClient, ApiProblemError, companyPath, createApiClient } from "./api-client";
import { LANG_STORAGE_KEY, Lang, translate } from "./i18n";
import { PERMS_IDLE, hasPermission, parsePermissions, permsError, permsLoading, permsReady } from "./permissions";
import type { PermState } from "./permissions";
import type { Me, Membership } from "./types";
import { pickSessionCompany } from "./auth-logic";


// Same sessionStorage keys as the existing app (app/page.tsx) so the login there carries over.
const TOKEN_KEY = "abos_token", COMPANY_KEY = "abos_company", ROLE_KEY = "abos_role";

type Phase = "loading" | "anon" | "ready" | "error";
interface SessionValue {
  phase: Phase;
  error: ApiProblemError | null;
  client: ApiClient;
  me: Me | null;
  orgs: Membership[];
  orgId: number | null;
  org: Membership | null;
  role: string;
  setOrg: (id: number) => void;
  /** Backend-driven (iam/permissions of the current company). False while loading or on error (fail closed). */
  can: (permission: string) => boolean;
  /** "loading" until the current company's permissions arrived; "error" if they could not be loaded. */
  permStatus: "loading" | "ready" | "error";
  permError: ApiProblemError | null;
  reloadPermissions: () => void;
  lang: Lang;
  /** false until the saved language preference has been read from localStorage (first client effect). */
  langReady: boolean;
  setLang: (l: Lang) => void;
  /** Same behaviour as the classic app: revoke the token server-side (best effort), clear the session keys, go to `/`. */
  logout: () => Promise<void>;
  t: (key: string, params?: Record<string, string | number>) => string;
}
const Ctx = createContext<SessionValue | null>(null);

export function useSession(): SessionValue {
  const v = useContext(Ctx);
  if (!v) throw new Error("useSession must be used inside <SessionProvider>");
  return v;
}

export function SessionProvider({ children, apiBase }: { children: React.ReactNode; apiBase?: string }) {
  const [phase, setPhase] = useState<Phase>("loading");
  const [error, setError] = useState<ApiProblemError | null>(null);
  const [me, setMe] = useState<Me | null>(null);
  const [orgId, setOrgId] = useState<number | null>(null);
  const [lang, setLangState] = useState<Lang>("ar");
  const [langReady, setLangReady] = useState(false);
  const [perms, setPerms] = useState<PermState>(PERMS_IDLE);
  const [permErr, setPermErr] = useState<ApiProblemError | null>(null);
  const [permTick, setPermTick] = useState(0);
  const tokenRef = useRef<string | null>(null);

  const client = useMemo(() => createApiClient({
    baseUrl: apiBase,
    getToken: () => tokenRef.current,
    onUnauthorized: () => {
      tokenRef.current = null;
      try { sessionStorage.removeItem(TOKEN_KEY); } catch { /* storage unavailable */ }
      setMe(null);
      setPhase("anon");
    },
  }), [apiBase]);

  useEffect(() => {
    try { const l = localStorage.getItem(LANG_STORAGE_KEY); if (l === "en" || l === "ar") setLangState(l); } catch { /* ignore */ }
    setLangReady(true);
    let token = "", savedOrg = "";
    try { token = sessionStorage.getItem(TOKEN_KEY) || ""; savedOrg = sessionStorage.getItem(COMPANY_KEY) || ""; } catch { /* ignore */ }
    if (!token) { setPhase("anon"); return; }
    tokenRef.current = token;
    let cancelled = false;
    client.get<Me>("/api/me").then((m) => {
      if (cancelled) return;
      setMe(m);
      const pick = pickSessionCompany(m.companies, savedOrg);
      setOrgId(pick ? pick.id : null);
      setPhase("ready");
    }).catch((e) => {
      if (cancelled) return;
      if (e instanceof ApiProblemError && e.status === 401) return; // onUnauthorized already set "anon"
      setError(e instanceof ApiProblemError ? e : new ApiProblemError(0, { title: "Error", detail: String(e) }));
      setPhase("error");
    });
    return () => { cancelled = true; };
  }, [client]);

  const orgs = me?.companies ?? [];
  const org = orgs.find((o) => o.id === orgId) ?? null;
  const role = org?.role ?? "";

  // Effective permissions of the current company: fetched once per company (and on explicit retry), never from a role table.
  useEffect(() => {
    if (phase !== "ready" || orgId === null) { setPerms(PERMS_IDLE); return; }
    let cancelled = false;
    setPerms(permsLoading(orgId)); setPermErr(null);
    client.get<unknown>(companyPath(orgId, "/iam/permissions")).then((body) => {
      if (cancelled) return;
      const set = parsePermissions(body, orgId);
      if (set) setPerms(permsReady(orgId, set));
      else { setPerms(permsError(orgId)); setPermErr(new ApiProblemError(0, { title: "Invalid permissions response" })); }
    }, (e) => {
      if (cancelled) return;
      setPerms(permsError(orgId));
      setPermErr(e instanceof ApiProblemError ? e : new ApiProblemError(0, { title: "Error", detail: String(e) }));
    });
    return () => { cancelled = true; };
  }, [client, phase, orgId, permTick]);
  const reloadPermissions = useCallback(() => setPermTick((n) => n + 1), []);

  const setOrg = useCallback((id: number) => {
    setOrgId(id);
    const o = me?.companies.find((c) => c.id === id);
    try { sessionStorage.setItem(COMPANY_KEY, String(id)); if (o) sessionStorage.setItem(ROLE_KEY, o.role); } catch { /* ignore */ }
  }, [me]);

  const setLang = useCallback((l: Lang) => {
    setLangState(l);
    try { localStorage.setItem(LANG_STORAGE_KEY, l); } catch { /* ignore */ }
  }, []);

  const logout = useCallback(async () => {
    try { if (tokenRef.current) await client.post("/api/auth/logout"); } catch { /* best effort, as in the classic app */ }
    try { sessionStorage.removeItem(TOKEN_KEY); sessionStorage.removeItem(COMPANY_KEY); sessionStorage.removeItem(ROLE_KEY); } catch { /* ignore */ }
    tokenRef.current = null;
    window.location.assign("/");
  }, [client]);

  const value: SessionValue = {
    phase, error, client, me, orgs, orgId, org, role, setOrg,
    can: (p) => hasPermission(perms, orgId, p),
    permStatus: perms.companyId === orgId && perms.status !== "idle" ? (perms.status as "loading" | "ready" | "error") : "loading", permError: permErr, reloadPermissions, lang, langReady, setLang, logout, t: (k, p) => translate(lang, k, p),
  };
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}
