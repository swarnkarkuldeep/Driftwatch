import { api } from "../api/client";
import { DiffView } from "../components/DiffView";
import { Icon } from "../components/Icon";
import { LineChart } from "../components/LineChart";
import { Notice, Panel, StatusBadge } from "../components/ui";
import { findingLabel } from "../lib/findings";
import { hrefs } from "../lib/router";
import { formatDate } from "../lib/time";
import { useApi } from "../lib/useApi";

export function PageDetail({ siteId, siteName, url }: { siteId: number; siteName: string; url: string }) {
  const page = useApi(() => api.page(siteId, url), [siteId, url]);

  return (
    <>
      <a href={hrefs.site(siteId)} className="mb-4 inline-flex items-center gap-1 text-sm text-muted hover:text-text">
        <Icon name="back" className="size-4" /> {siteName}
      </a>
      <h1 className="m-0 mb-6 break-all font-mono text-xl font-normal sm:text-2xl">{url}</h1>

      {page.error ? <Notice>{page.error.message}</Notice> : !page.data ? <p className="text-sm text-muted">Loading…</p> : (
        <div className="flex flex-col gap-6">
          <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_22rem]">
            <Panel className="p-5 sm:p-6">
              <LineChart title="Response time per crawl" unit=" ms"
                points={page.data.timings.map((t) => ({ label: formatDate(t.started_at), value: t.response_ms }))} />
              <p className="mt-3 text-xs text-muted">
                Latest: {(() => { const t = page.data.timings.at(-1)!; return `${t.status_code ?? "no response"}, ${t.outcome}`; })()}
              </p>
            </Panel>
            <Panel className="p-5 sm:p-6">
              <h2 className="m-0 mb-4 text-lg font-semibold">Problems on this page</h2>
              {page.data.findings.length === 0 ? <p className="text-sm text-muted">None in the latest crawl.</p> : (
                <ul className="m-0 flex list-none flex-col gap-3 p-0">
                  {page.data.findings.map((f) => (
                    <li key={`${f.type}|${f.detail_key}`} className="flex flex-col gap-1">
                      <span className="flex items-center justify-between gap-2 text-sm font-medium">{findingLabel(f.type)} <StatusBadge status={f.status} /></span>
                      {f.detail_key && f.detail_key !== url && <span className="break-all font-mono text-xs text-muted">{f.detail_key}</span>}
                    </li>
                  ))}
                </ul>
              )}
            </Panel>
          </div>

          <Panel className="p-5 sm:p-6">
            <h2 className="m-0 text-lg font-semibold">Content changes</h2>
            <p className="mt-1 mb-5 text-sm text-muted">The page's main text, compared crawl to crawl. Dates, times and other noise are ignored.</p>
            {page.data.changes.length === 0 ? <p className="text-sm text-muted">The text has not changed since it was first crawled.</p> : (
              <div className="flex flex-col gap-6">
                {[...page.data.changes].reverse().map((c) => (
                  <div key={c.crawl_id}>
                    <p className="m-0 mb-2 text-sm">Changed in crawl {c.crawl_id} <span className="text-muted">({formatDate(c.started_at)})</span></p>
                    <DiffView diff={c.diff} />
                  </div>
                ))}
              </div>
            )}
          </Panel>
        </div>
      )}
    </>
  );
}
