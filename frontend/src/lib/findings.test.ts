import { describe, expect, it } from "vitest";
import type { Finding } from "../api/types";
import { countByStatus, flattenGroups, groupFindings } from "./findings";

const f = (type: string, page: string, status: Finding["status"]): Finding => ({
  type, page_url: `http://a.test${page}`, detail_key: "", detail: {}, status,
});

describe("groupFindings", () => {
  it("groups by type then status", () => {
    const grouped = groupFindings([
      f("broken_link", "/a", "new"), f("broken_link", "/b", "fixed"),
      f("broken_link", "/c", "new"), f("missing_title", "/a", "ongoing"),
    ]);
    expect(Object.keys(grouped)).toEqual(["broken_link", "missing_title"]);
    expect(grouped.broken_link.new!.map((x) => x.page_url)).toEqual(["http://a.test/a", "http://a.test/c"]);
    expect(grouped.broken_link.fixed).toHaveLength(1);
    expect(grouped.missing_title.ongoing).toHaveLength(1);
    expect(grouped.missing_title.new).toBeUndefined();
  });

  it("is empty for no findings", () => {
    expect(groupFindings([])).toEqual({});
  });
});

describe("status badge counts", () => {
  it("test_status_badge_counts_match_findings", () => {
    const findings = [f("x", "/a", "new"), f("x", "/b", "new"), f("x", "/c", "unverified"), f("x", "/d", "fixed")];
    expect(countByStatus(findings)).toEqual({ new: 2, ongoing: 0, fixed: 1, unverified: 1 });
  });

  it("flattens API groups back into findings with their type", () => {
    const flat = flattenGroups([{ type: "noindex", counts: { new: 1 }, findings: [
      { page_url: "http://a.test/", detail_key: "", detail: {}, status: "new" }] }]);
    expect(flat).toEqual([{ type: "noindex", page_url: "http://a.test/", detail_key: "", detail: {}, status: "new" }]);
  });
});
