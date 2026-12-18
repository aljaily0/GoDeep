import type { ReactNode } from "react";

export interface AppShellProps {
  dir: "rtl" | "ltr";
  lang: string;
  collapsed: boolean;
  mobileOpen: boolean;
  skipLabel: string;
  /** false until the saved language has been read; the chrome stays hidden so the SSR default (Arabic) never flashes. */
  langReady?: boolean;
  mainId?: string;
  header: ReactNode;
  sidebar: ReactNode;
  /** Closes the off-canvas sidebar (backdrop click). */
  onBackdrop: () => void;
  children: ReactNode;
}

/** Page frame: skip link, sticky command bar, sidebar column (off-canvas on mobile) and the main landmark. */
export function AppShell({ dir, lang, collapsed, mobileOpen, skipLabel, langReady = true, mainId = "au-main", header, sidebar, onBackdrop, children }: AppShellProps) {
  return (
    <div className="aurora au-shell" dir={dir} lang={lang} data-collapsed={collapsed} data-mobile-open={mobileOpen} data-lang-ready={langReady}>
      <a className="au-skip" href={`#${mainId}`}>{skipLabel}</a>
      {header}
      <div className="au-body">
        <aside className="au-sidebar" id="au-sidebar">{sidebar}</aside>
        <div className="au-backdrop" onClick={onBackdrop} aria-hidden="true" />
        <main id={mainId} className="au-main" tabIndex={-1}>{children}</main>
      </div>
    </div>
  );
}
