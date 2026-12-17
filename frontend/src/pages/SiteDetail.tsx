import { useState } from "react";
import { api } from "../api/client";
import { STATUSES, type FindingStatus, type SiteOverview } from "../api/types";
import { DeleteSiteDialog } from "../components/DeleteSiteDialog";
import { Icon } from "../components/Icon";
import { LineChart } from "../components/LineChart";
import { LiveCrawl } from "../components/LiveCrawl";
import { Waterline } from "../components/Waterline";
import { Button, HarbourPanel, healthWord, Notice, Panel, StatusBadge } from "../components/ui";
import { countByStatus, findingLabel, flattenGroups, groupFindings } from "../lib/findings";
import { hrefs } from "../lib/router";
import { formatDate, formatInterval, formatRelativeTime } from "../lib/time";
import { useApi } from "../lib/useApi";

export function SiteDetail({ site, reloadSites }: { site: SiteOverview; reloadSites: () => void }) {
  const [crawlId, setCrawlId] = useState<number | undefined>(undefined);
  const [filter, setFilter] = useState<FindingStatus | "all">("all");
  const [removing, setRemoving] = useState(false);
  const findings = useApi(() => api.findings(site.id, crawlId), [site.id, crawlId, site.last_crawl?.id]);
  const trends = useApi(() => api.trends(site.id), [site.id, site.last_crawl?.id]);
  const shownCrawl = findings.data?.crawl_id ?? null;
  const dead = useApi(() => (shownCrawl ? api.dead(shownCrawl) : Promise.resolve([])), [shownCrawl]);

  const all = findings.data ? flattenGroups(findings.data.groups) : [];
  const visible = filter === "all" ? all : all.filter((f) => f.status === filter);
  const grouped = groupFindings(visible);
  const points = trends.data ?? [];
  const label = (p: (typeof points)[number]) => formatDate(p.started_at);
  const health = findings.data?.health_score ?? null;

  return (
    <>
      <a href={hrefs.overview()} className="mb-4 inline-flex items-center gap-1 text-sm text-muted hover:text-text">
        <Icon name="back" className="size-4" /> All sites
      </a>
      <div className="mb-6">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <h1 className="m-0 text-3xl font-semibold tracking-tight">{site.name}</h1>
          <Button icon="trash" onClick={() => setRemoving(true)}>Delete site</Button>
        </div>
        <p className="mt-2 text-sm text-muted">
          <span className="font-mono">{site.url}</span>
          <span className="mx-2">/</span>{site.enabled ? formatInterval(site.interval_hours) : "Schedule paused"}
          {site.last_crawl && <><span className="mx-2">/</span>last crawled {formatRelativeTime(site.last_crawl.started_at)}</>}
        </p>
      </div>

      <DeleteSiteDialog site={site} open={removing} crawling={site.running_crawl_id !== null}
        onClose={() => setRemoving(false)}
        onDeleted={() => { setRemoving(false); window.location.hash = hrefs.overview(); reloadSites(); }} />

      {site.running_crawl_id !== null && (
        <div className="mb-6"><LiveCrawl crawlId={site.running_crawl_id} onFinished={() => { setCrawlId(undefined); reloadSites(); }} /></div>
      )}

      <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_22rem]">
        <div className="flex min-w-0 flex-col gap-6">
          <Panel className="p-5 sm:p-6">
            <div className="mb-5 flex flex-wrap items-center justify-between gap-3">
              <h2 className="m-0 text-lg font-semibold">Problems{shownCrawl && <span className="font-normal text-muted"> in crawl {shownCrawl}</span>}</h2>
              {points.length > 1 && (
                <label className="flex items-center gap-2 text-sm text-muted">Crawl
                  <select value={crawlId ?? ""} onChange={(e) => setCrawlId(e.target.value ? Number(e.target.value) : undefined)}
                    className="h-8 rounded-lg border border-line bg-paper px-2 text-text">
                    <option value="">Latest</option>
                    {[...points].reverse().map((p) => <option key={p.crawl_id} value={p.crawl_id}>{p.crawl_id}: {label(p)}</option>)}
                  </select>
                </label>
              )}
            </div>

            {findings.data && (
              <div role="group" aria-label="Show problems by status" className="mb-5 flex flex-wrap gap-2">
                {(["all", ...STATUSES] as const).map((s) => {
                  const count = s === "all" ? all.length : findings.data!.counts[s];
                  return (
                    <button key={s} type="button" onClick={() => setFilter(s)} aria-pressed={filter === s}
                      className="rounded-full aria-pressed:ring-2 aria-pressed:ring-text">
                      {s === "all" ? <span className="inline-flex rounded-full border border-line px-2.5 py-0.5 text-xs">All {count}</span> : <StatusBadge status={s} count={count} />}
                    </button>
                  );
                })}
              </div>
            )}

            {findings.error ? <Notice>{findings.error.message}</Notice>
              : findings.loading && !findings.data ? <p className="text-sm text-muted">Loading problems…</p>
              : findings.data?.crawl_id === null ? <Notice>No finished crawl yet. Problems appear here once the first crawl ends.</Notice>
              : visible.length === 0 ? <Notice>{filter === "all" ? "No problems found in this crawl." : "None with this status."}</Notice>
              : (
                <div className="flex flex-col divide-y divide-line">
                  {Object.entries(grouped).map(([type, byStatus]) => {
                    const items = STATUSES.flatMap((s) => byStatus[s] ?? []);
                    const counts = countByStatus(items);
                    return (
                      <details key={type} className="group py-3" open={Object.keys(grouped).length <= 3}>
                        <summary className="flex cursor-pointer list-none flex-wrap items-center gap-x-3 gap-y-2 py-1">
                          <Icon name="back" className="size-4 -rotate-180 text-muted transition-transform group-open:-rotate-90" />
                          <span className="min-w-0 font-medium">{findingLabel(type)} <span className="font-normal text-muted">{items.length}</span></span>
                          <span className="ml-auto flex flex-wrap gap-1.5">
                            {STATUSES.filter((s) => counts[s] > 0).map((s) => <StatusBadge key={s} status={s} count={counts[s]} />)}
                          </span>
                        </summary>
                        <ul className="m-0 mt-2 list-none p-0 pl-7">
                          {items.map((f) => (
                            <li key={`${f.page_url}|${f.detail_key}|${f.status}`} className="flex flex-wrap items-baseline gap-x-3 gap-y-1 py-1.5 text-sm">
                              <a href={hrefs.page(site.id, f.page_url)} className="min-w-0 break-all font-mono text-[13px] hover:underline">{f.page_url}</a>
                              {f.detail_key && f.detail_key !== f.page_url && <span className="min-w-0 break-all font-mono text-[13px] text-muted">{f.detail_key}</span>}
                              <span className="ml-auto"><StatusBadge status={f.status} /></span>
                            </li>
                          ))}
                        </ul>
                      </details>
                    );
                  })}
                </div>
              )}
          </Panel>

          {dead.data && dead.data.length > 0 && (
            <Panel className="p-5 sm:p-6">
              <h2 className="m-0 text-lg font-semibold">Failed on our side</h2>
              <p className="mt-1 mb-4 text-sm text-muted">Workers crashed or stalled on these URLs three times, so they were set aside. This says nothing about the site; it is not counted in its health.</p>
              <ul className="m-0 list-none p-0 text-sm">
                {dead.data.map((d) => <li key={d.url} className="border-t border-line py-2 font-mono text-[13px] break-all">{d.url}</li>)}
              </ul>
            </Panel>
          )}
        </div>

        <div className="order-first flex flex-col gap-6 lg:order-none">
          <HarbourPanel className="relative overflow-hidden">
            {/* The panel is the tank: water stands at the health level, its surface tracing past crawls. */}
            <Waterline scores={points.map((p) => p.health_score)} height={100}
              className="pointer-events-none absolute inset-0 h-full w-full text-on-harbour" />
            <div className="relative px-6 pt-12 pb-8">
              <p className="m-0 text-sm text-on-harbour-muted">Health</p>
              <p className="m-0 mt-1 text-6xl font-medium tracking-tight">{health ?? "–"}<span className="text-2xl text-on-harbour-muted">/100</span></p>
              <p className="m-0 mt-1 text-sm text-on-harbour-muted">{healthWord(health)}</p>
              {points.length > 1 && <p className="m-0 mt-3 text-xs text-on-harbour-muted">The water level traces health over the last {points.length} crawls.</p>}
            </div>
            {findings.data && (
              <dl className="relative grid grid-cols-3 divide-x divide-harbour-line border-t border-harbour-line">
                {(["new", "fixed", "ongoing"] as const).map((s) => (
                  <div key={s} className="px-4 py-3">
                    <dt className="text-xs text-on-harbour-muted">{s === "new" ? "New" : s === "fixed" ? "Fixed" : "Ongoing"}</dt>
                    <dd className="m-0 text-xl font-medium">{findings.data!.counts[s]}</dd>
                  </div>
                ))}
              </dl>
            )}
          </HarbourPanel>

          <Panel className="p-5">
            <LineChart title="Open problems" points={points.map((p) => ({ label: label(p), value: p.open }))} />
          </Panel>
          <Panel className="p-5">
            <LineChart title="Average response time" unit=" ms" points={points.map((p) => ({ label: label(p), value: p.avg_response_ms }))} />
          </Panel>
          <Panel className="p-5">
            <LineChart title="Health" max={100} points={points.map((p) => ({ label: label(p), value: p.health_score }))} />
          </Panel>
        </div>
      </div>
    </>
  );
}
