import type {
  CrawlDetail, DeadJob, PageDetail, Site, SiteFindings, SiteOverview, TrendPoint,
} from "./types";

export class ApiError extends Error {
  constructor(public status: number, message: string) { super(message); }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`/api${path}`, {
    ...init,
    headers: init?.body ? { "content-type": "application/json" } : undefined,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const detail = body?.detail;
    // FastAPI validation errors are a list; our own errors are a string.
    const message = Array.isArray(detail) ? detail.map((d: { msg: string }) => d.msg).join("; ") : detail;
    throw new ApiError(response.status, message || `Request failed (${response.status})`);
  }
  if (response.status === 204) return undefined as T; // No Content: nothing to parse
  return response.json() as Promise<T>;
}

const json = (method: string, body: unknown): RequestInit => ({ method, body: JSON.stringify(body) });

export type SiteInput = { url?: string; name?: string; interval_hours?: number; enabled?: boolean };

export const api = {
  sites: () => request<SiteOverview[]>("/sites"),
  site: (id: number) => request<Site>(`/sites/${id}`),
  createSite: (input: SiteInput) => request<Site>("/sites", json("POST", input)),
  updateSite: (id: number, input: SiteInput) => request<Site>(`/sites/${id}`, json("PATCH", input)),
  deleteSite: (id: number) => request<void>(`/sites/${id}`, { method: "DELETE" }),
  trigger: (id: number) => request<{ crawl_id: number; created: boolean }>(`/sites/${id}/trigger`, { method: "POST" }),
  findings: (id: number, crawlId?: number) =>
    request<SiteFindings>(`/sites/${id}/findings${crawlId ? `?crawl_id=${crawlId}` : ""}`),
  trends: (id: number) => request<TrendPoint[]>(`/sites/${id}/trends`),
  page: (siteId: number, url: string) =>
    request<PageDetail>(`/pages?site_id=${siteId}&url=${encodeURIComponent(url)}`),
  crawl: (id: number) => request<CrawlDetail>(`/crawls/${id}`),
  dead: (crawlId: number) => request<DeadJob[]>(`/crawls/${crawlId}/dead`),
};
