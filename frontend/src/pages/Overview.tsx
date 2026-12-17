import { useState } from "react";
import { api } from "../api/client";
import type { SiteOverview, TrendPoint } from "../api/types";
import { Icon } from "../components/Icon";
import { DeleteSiteDialog } from "../components/DeleteSiteDialog";
import { SiteDialog } from "../components/SiteDialog";
import { Waterline } from "../components/Waterline";
import { Button, HarbourPanel, healthWord, Notice } from "../components/ui";
import { hrefs } from "../lib/router";
import { formatInterval, formatRelativeTime } from "../lib/time";
import { useApi } from "../lib/useApi";

export function Overview({ sites, reload }: { sites: SiteOverview[]; reload: () => void }) {
  const [editing, setEditing] = useState<SiteOverview | null>(null);
  const [removing, setRemoving] = useState<SiteOverview | null>(null);
  const [busy, setBusy] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  // One trends call per site: a single user monitors a handful of sites.
  const trends = useApi(() => Promise.all(sites.map((s) => api.trends(s.id).then((t) => [s.id, t] as const)))
    .then((pairs) => new Map<number, TrendPoint[]>(pairs)), [sites.map((s) => `${s.id}:${s.last_crawl?.id}`).join()]);

  async function crawlNow(site: SiteOverview) {
    setBusy(site.id); setError(null);
    try { await api.trigger(site.id); reload(); window.location.hash = hrefs.site(site.id); }
    catch (e) { setError((e as Error).message); }
    finally { setBusy(null); }
  }

  const newIssues = sites.reduce((n, s) => n + s.new_issues, 0);
  const scored = sites.filter((s) => s.health_score !== null);
  const worst = scored.length ? scored.reduce((a, b) => ((a.health_score ?? 0) <= (b.health_score ?? 0) ? a : b)) : null;

  if (sites.length === 0) {
    return (
      <div className="mx-auto max-w-md py-20 text-center">
        <h1 className="text-2xl font-semibold">Watch your first site</h1>
        <p className="mt-2 text-muted">Add a site and Driftwatch crawls it on a schedule, then shows broken links, slow pages, SEO problems and content changes, crawl after crawl.</p>
        <p className="mt-6 text-sm text-muted">Use <span className="font-medium text-text">Add site</span> at the top right.</p>
      </div>
    );
  }

  return (
    <>
      <div className="mb-8 grid gap-4 lg:grid-cols-[minmax(0,1fr)_27rem]">
        <div>
          <h1 className="m-0 text-3xl font-semibold tracking-tight">Sites</h1>
          <p className="mt-2 max-w-prose text-muted">
            {newIssues === 0 ? "No new problems since the last crawls." : `${newIssues} new problem${newIssues === 1 ? "" : "s"} found in the latest crawls.`}
          </p>
        </div>
        <HarbourPanel className="grid grid-cols-3 divide-x divide-harbour-line">
          <Stat value={sites.length} label="Monitored" />
          <Stat value={newIssues} label="New problems" />
          <Stat value={worst?.health_score ?? "–"} label={worst ? `Lowest: ${worst.name}` : "Lowest health"} />
        </HarbourPanel>
      </div>

      {error && <div className="mb-4"><Notice>{error}</Notice></div>}

      {/* Wide screens: a table with a dark header row. */}
      <div className="hidden overflow-x-auto rounded-2xl border border-line md:block">
        <table className="w-full text-sm">
          <thead className="bg-harbour text-left text-on-harbour-muted">
            <tr>
              <th className="px-3 py-3 font-normal xl:px-5">Site</th>
              <th className="px-3 py-3 font-normal xl:px-5">Health</th>
              <th className="px-3 py-3 font-normal xl:px-5">Last crawl</th>
              <th className="px-3 py-3 font-normal xl:px-5">New problems</th>
              <th className="hidden px-3 py-3 font-normal xl:table-cell xl:px-5">Schedule</th>
              <th className="px-3 py-3 font-normal xl:px-5"><span className="sr-only">Actions</span></th>
            </tr>
          </thead>
          <tbody>
            {sites.map((s) => (
              <tr key={s.id} className="border-t border-line">
                <td className="px-3 py-4 xl:px-5">
                  <a href={hrefs.site(s.id)} className="font-medium hover:underline">{s.name}</a>
                  <div className="font-mono text-xs break-all text-muted">{s.url}</div>
                </td>
                <td className="px-3 py-4 xl:px-5">
                  <div className="flex items-center gap-3">
                    <span className="w-8 text-lg font-medium">{s.health_score ?? "–"}</span>
                    <Waterline scores={(trends.data?.get(s.id) ?? []).map((t) => t.health_score)} height={28} className="hidden h-7 w-24 text-text xl:block" />
                  </div>
                </td>
                <td className="px-3 py-4 xl:px-5 text-muted">
                  {s.running_crawl_id !== null ? <span className="flex items-center gap-1.5 text-text"><span className="size-2 animate-pulse rounded-full bg-fixed" /> Crawling now</span>
                    : s.last_crawl ? formatRelativeTime(s.last_crawl.started_at) : "Never"}
                </td>
                <td className="px-3 py-4 xl:px-5">{s.new_issues > 0 ? <span className="flex items-center gap-1.5"><span className="size-2 rounded-full bg-new" />{s.new_issues}</span> : <span className="text-muted">None</span>}</td>
                <td className="hidden px-5 py-4 text-muted xl:table-cell">{s.enabled ? formatInterval(s.interval_hours) : "Paused"}</td>
                <td className="px-3 py-4 xl:px-5">
                  <div className="flex justify-end gap-2">
                    <Button icon="refresh" onClick={() => crawlNow(s)} disabled={busy === s.id || s.running_crawl_id !== null}
                      aria-label={`Crawl ${s.name} now`} title="Crawl now"><span className="hidden xl:inline">Crawl now</span></Button>
                    <Button icon="edit" onClick={() => setEditing(s)} aria-label={`Edit ${s.name}`} title="Edit" />
                    <Button icon="trash" onClick={() => setRemoving(s)} aria-label={`Delete ${s.name}`} title="Delete" />
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* Narrow screens: one card per site. */}
      <ul className="m-0 flex list-none flex-col gap-3 p-0 md:hidden">
        {sites.map((s) => (
          <li key={s.id} className="rounded-2xl border border-line p-4">
            <div className="flex items-start justify-between gap-3">
              <a href={hrefs.site(s.id)} className="min-w-0">
                <div className="font-medium">{s.name}</div>
                <div className="truncate font-mono text-xs text-muted">{s.url}</div>
              </a>
              <span className="text-2xl font-medium">{s.health_score ?? "–"}</span>
            </div>
            <dl className="mt-3 grid grid-cols-2 gap-2 text-sm">
              <div><dt className="text-xs text-muted">Last crawl</dt><dd className="m-0">{s.running_crawl_id ? "Crawling now" : s.last_crawl ? formatRelativeTime(s.last_crawl.started_at) : "Never"}</dd></div>
              <div><dt className="text-xs text-muted">New problems</dt><dd className="m-0">{s.new_issues}</dd></div>
            </dl>
            <div className="mt-3 flex gap-2">
              <Button icon="refresh" className="flex-1" onClick={() => crawlNow(s)} disabled={busy === s.id || s.running_crawl_id !== null}>Crawl now</Button>
              <Button icon="edit" onClick={() => setEditing(s)} aria-label={`Edit ${s.name}`} />
                    <Button icon="trash" onClick={() => setRemoving(s)} aria-label={`Delete ${s.name}`} />
            </div>
          </li>
        ))}
      </ul>

      <p className="mt-4 flex items-center gap-2 text-xs text-muted">
        <Icon name="check" className="size-3.5" /> Health is out of 100, from the latest finished crawl. {worst && `${worst.name} is ${healthWord(worst.health_score).toLowerCase()}.`}
      </p>

      <SiteDialog site={editing ?? undefined} open={editing !== null} onClose={() => setEditing(null)} onSaved={reload} />
      {removing && (
        <DeleteSiteDialog site={removing} open crawling={removing.running_crawl_id !== null}
          onClose={() => setRemoving(null)} onDeleted={() => { setRemoving(null); reload(); }} />
      )}
    </>
  );
}

function Stat({ value, label }: { value: number | string; label: string }) {
  return (
    <div className="min-w-0 px-4 py-4 sm:px-5">
      <div className="text-3xl font-medium">{value}</div>
      <div className="mt-1 text-xs leading-snug text-on-harbour-muted">{label}</div>
    </div>
  );
}
