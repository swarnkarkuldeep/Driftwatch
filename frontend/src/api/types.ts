// Shapes of the /api responses (backend/driftwatch/api/routes.py).

export type FindingStatus = "new" | "ongoing" | "fixed" | "unverified";
export const STATUSES: FindingStatus[] = ["new", "ongoing", "fixed", "unverified"];

export interface CrawlSummary {
  id: number;
  status: "running" | "finished" | "failed";
  started_at: string;
  finished_at: string | null;
  health_score: number | null;
}

export interface Site {
  id: number;
  url: string;
  name: string;
  interval_hours: number;
  enabled: boolean;
}

export interface SiteOverview extends Site {
  last_crawl: CrawlSummary | null;
  health_score: number | null;
  new_issues: number;
  running_crawl_id: number | null;
}

export interface Finding {
  type: string;
  page_url: string;
  detail_key: string;
  detail: Record<string, unknown>;
  status: FindingStatus;
}

export interface FindingGroup {
  type: string;
  counts: Partial<Record<FindingStatus, number>>;
  findings: Omit<Finding, "type">[];
}

export interface SiteFindings {
  crawl_id: number | null;
  health_score: number | null;
  counts: Record<FindingStatus, number>;
  groups: FindingGroup[];
}

export interface TrendPoint {
  crawl_id: number;
  started_at: string;
  finished_at: string | null;
  health_score: number | null;
  pages_crawled: number;
  avg_response_ms: number | null;
  new: number;
  fixed: number;
  open: number;
}

export interface PageDetail {
  url: string;
  timings: { crawl_id: number; started_at: string; status_code: number | null; outcome: string; response_ms: number | null }[];
  findings: Omit<Finding, "page_url">[];
  changes: { crawl_id: number; started_at: string; diff: string }[];
}

export interface Progress {
  pages_crawled: number;
  queue_size: number;
  running: number;
  errors: number;
  dead: number;
}

export interface CrawlDetail extends CrawlSummary {
  site_id: number;
  capped: boolean;
  progress: Progress;
}

export interface DeadJob {
  url: string;
  kind: string;
  depth: number;
  infra_attempts: number;
  finished_at: string | null;
}
