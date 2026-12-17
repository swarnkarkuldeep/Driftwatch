import { useEffect, useState, type ReactNode } from "react";
import type { SiteOverview } from "../api/types";
import { hrefs, type Route } from "../lib/router";
import { Icon } from "./Icon";

function useTheme() {
  const [theme, setTheme] = useState<"light" | "dark">(() =>
    (localStorage.getItem("theme") as "light" | "dark" | null)
      ?? (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"));
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem("theme", theme);
  }, [theme]);
  return [theme, () => setTheme(theme === "dark" ? "light" : "dark")] as const;
}

function Wordmark() {
  return (
    <a href={hrefs.overview()} className="flex items-center gap-2.5 font-semibold">
      <svg viewBox="0 0 32 32" className="size-8" aria-hidden="true">
        <rect width="32" height="32" rx="8" fill="var(--harbour)" />
        <path d="M5 19c4 0 4-3 8-3s4 3 8 3 4-3 6-3" stroke="white" strokeWidth="2.5" fill="none" strokeLinecap="round" />
      </svg>
      Driftwatch
    </a>
  );
}

/** Sidebar (sites), top bar (page actions, theme), footer (connection state). */
export function Shell({ route, sites, apiUp, actions, children }: {
  route: Route; sites: SiteOverview[]; apiUp: boolean | null; actions?: ReactNode; children: ReactNode;
}) {
  const [theme, toggleTheme] = useTheme();
  const [menuOpen, setMenuOpen] = useState(false);
  useEffect(() => setMenuOpen(false), [route]);
  const running = sites.filter((s) => s.running_crawl_id !== null).length;
  const currentSite = route.name === "overview" ? null : route.siteId;

  const nav = (
    <nav aria-label="Sites" className="flex flex-col gap-0.5 text-sm">
      <a href={hrefs.overview()} aria-current={route.name === "overview" ? "page" : undefined}
        className="flex items-center gap-2.5 rounded-lg px-3 py-2 text-muted hover:text-text aria-[current]:bg-paper aria-[current]:text-text aria-[current]:font-medium">
        <Icon name="sites" className="size-4" /> All sites
      </a>
      {sites.length > 0 && <p className="mt-5 mb-1.5 px-3 text-xs text-muted">Monitored</p>}
      {sites.map((s) => (
        <a key={s.id} href={hrefs.site(s.id)} aria-current={currentSite === s.id ? "page" : undefined}
          className="flex items-center justify-between gap-2 rounded-lg px-3 py-2 text-muted hover:text-text aria-[current]:bg-paper aria-[current]:text-text aria-[current]:font-medium">
          <span className="truncate">{s.name}</span>
          {s.running_crawl_id !== null
            ? <span className="size-2 shrink-0 animate-pulse rounded-full bg-fixed" title="Crawling now" />
            : s.health_score !== null && <span className="text-xs">{s.health_score}</span>}
        </a>
      ))}
    </nav>
  );

  return (
    <div className="min-h-screen lg:grid lg:grid-cols-[15rem_minmax(0,1fr)]">
      <aside className="hidden border-r border-line bg-rail lg:flex lg:flex-col lg:sticky lg:top-0 lg:h-screen">
        <div className="flex h-16 items-center border-b border-line px-5"><Wordmark /></div>
        <div className="flex-1 overflow-y-auto p-3">{nav}</div>
      </aside>

      <div className="flex min-h-screen min-w-0 flex-col">
        <header className="sticky top-0 z-10 flex h-16 items-center gap-3 border-b border-line bg-paper/90 px-4 backdrop-blur sm:px-8">
          <button type="button" className="lg:hidden" onClick={() => setMenuOpen(!menuOpen)} aria-expanded={menuOpen} aria-label="Sites menu">
            <Icon name={menuOpen ? "close" : "menu"} />
          </button>
          <div className="lg:hidden"><Wordmark /></div>
          <p className="hidden items-center gap-2 text-sm text-muted sm:flex">
            <Icon name="pulse" className="size-4" />
            {running === 0 ? "No crawls running" : `${running} crawl${running === 1 ? "" : "s"} running`}
          </p>
          <div className="ml-auto flex items-center gap-2">
            {actions}
            <button type="button" onClick={toggleTheme} aria-label={theme === "dark" ? "Use light theme" : "Use dark theme"}
              className="grid size-9 place-items-center rounded-lg border border-line hover:bg-rail">
              <Icon name={theme === "dark" ? "sun" : "moon"} className="size-4" />
            </button>
          </div>
        </header>
        {menuOpen && <div className="border-b border-line bg-rail p-3 lg:hidden">{nav}</div>}

        <main className="mx-auto w-full max-w-6xl flex-1 px-4 py-8 sm:px-8">{children}</main>

        <footer className="flex flex-wrap items-center gap-x-6 gap-y-2 border-t border-line px-4 py-4 text-xs text-muted sm:px-8">
          <span className="flex items-center gap-1.5">
            {apiUp === false
              ? <><span className="size-2 rounded-full bg-new" /> API unreachable: is <code className="font-mono">docker compose up</code> running?</>
              : <><Icon name="check" className="size-3.5" /> API connected</>}
          </span>
          <span className="flex items-center gap-1.5"><Icon name="check" className="size-3.5" /> Crawls respect robots.txt</span>
          <span className="ml-auto">Driftwatch</span>
        </footer>
      </div>
    </div>
  );
}
