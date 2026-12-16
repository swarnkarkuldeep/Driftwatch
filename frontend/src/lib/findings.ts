import { STATUSES, type Finding, type FindingGroup, type FindingStatus } from "../api/types";

export type Grouped = Record<string, Partial<Record<FindingStatus, Finding[]>>>;

/** Findings by type, then by status; types and findings keep their input order. */
export function groupFindings(findings: Finding[]): Grouped {
  const out: Grouped = {};
  for (const finding of findings) {
    const byStatus = (out[finding.type] ??= {});
    (byStatus[finding.status] ??= []).push(finding);
  }
  return out;
}

export function countByStatus(findings: Finding[]): Record<FindingStatus, number> {
  const counts = Object.fromEntries(STATUSES.map((s) => [s, 0])) as Record<FindingStatus, number>;
  for (const finding of findings) counts[finding.status] += 1;
  return counts;
}

/** The API sends findings grouped by type without repeating the type on each one. */
export function flattenGroups(groups: FindingGroup[]): Finding[] {
  return groups.flatMap((g) => g.findings.map((f) => ({ type: g.type, ...f })));
}

/** Plain-language names for finding types, as a site owner would say them. */
export const FINDING_LABELS: Record<string, string> = {
  broken_link: "Broken links",
  timeout: "Links that time out",
  redirect_chain_too_long: "Long redirect chains",
  redirect_loop: "Redirect loops",
  intermittent: "Pages that fail now and then",
  slow_page: "Slower than usual",
  ssl_expiring: "Certificate expiring soon",
  missing_title: "Missing title",
  missing_meta_description: "Missing description",
  missing_h1: "Missing main heading",
  image_without_alt: "Images without alt text",
  noindex: "Hidden from search engines",
  duplicate_title: "Duplicate titles",
  duplicate_meta_description: "Duplicate descriptions",
  broken_canonical: "Canonical points to a broken page",
};

export const findingLabel = (type: string) => FINDING_LABELS[type] ?? type.replaceAll("_", " ");

export const STATUS_LABELS: Record<FindingStatus, string> = {
  new: "New",
  ongoing: "Ongoing",
  fixed: "Fixed",
  unverified: "Not rechecked",
};
