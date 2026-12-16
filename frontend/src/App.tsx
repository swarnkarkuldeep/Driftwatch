import { useEffect, useState } from "react";
import { api } from "./api/client";
import { Shell } from "./components/Shell";
import { SiteDialog } from "./components/SiteDialog";
import { Button, Notice } from "./components/ui";
import { Overview } from "./pages/Overview";
import { PageDetail } from "./pages/PageDetail";
import { SiteDetail } from "./pages/SiteDetail";
import { hrefs, useRoute } from "./lib/router";
import { useApi } from "./lib/useApi";

export function App() {
  const route = useRoute();
  const sites = useApi(api.sites, []);
  const [adding, setAdding] = useState(false);
  const list = sites.data ?? [];
  const anyRunning = list.some((s) => s.running_crawl_id !== null);

  // While anything crawls, refresh the overview every 5 s so "Crawling now" clears by itself.
  useEffect(() => {
    if (!anyRunning) return;
    const timer = setInterval(sites.reload, 5000);
    return () => clearInterval(timer);
  }, [anyRunning, sites.reload]);

  const site = route.name === "overview" ? undefined : list.find((s) => s.id === route.siteId);
  let body;
  if (sites.error && !sites.data) body = <Notice>Could not reach the API ({sites.error.message}). Start it with docker compose up.</Notice>;
  else if (!sites.data) body = <p className="text-sm text-muted">Loading…</p>;
  else if (route.name === "overview") body = <Overview sites={list} reload={sites.reload} />;
  else if (!site) body = <Notice>There is no site {route.siteId}. <a className="underline" href={hrefs.overview()}>See all sites</a>.</Notice>;
  else if (route.name === "site") body = <SiteDetail site={site} reloadSites={sites.reload} />;
  else body = <PageDetail siteId={site.id} siteName={site.name} url={route.url} />;

  return (
    <Shell route={route} sites={list} apiUp={sites.error ? false : sites.data ? true : null}
      actions={<Button variant="primary" icon="plus" onClick={() => setAdding(true)}>Add site</Button>}>
      {body}
      <SiteDialog open={adding} onClose={() => setAdding(false)}
        onSaved={(s) => { sites.reload(); window.location.hash = hrefs.site(s.id); }} />
    </Shell>
  );
}
