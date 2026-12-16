import { describe, expect, it } from "vitest";
import { parseUnifiedDiff, sideBySide } from "./diff";

const DIFF = [
  "--- before", "+++ after", "@@ -1,4 +1,4 @@",
  " Welcome to the shop", "-Prices from $10", "-Free delivery", "+Prices from $12", " Contact us",
].join("\n");

describe("parseUnifiedDiff", () => {
  it("turns a diff into added, removed and context rows, without file headers", () => {
    expect(parseUnifiedDiff(DIFF)).toEqual([
      { kind: "hunk", text: "@@ -1,4 +1,4 @@" },
      { kind: "context", text: "Welcome to the shop" },
      { kind: "removed", text: "Prices from $10" },
      { kind: "removed", text: "Free delivery" },
      { kind: "added", text: "Prices from $12" },
      { kind: "context", text: "Contact us" },
    ]);
  });

  it("is empty for an empty diff", () => {
    expect(parseUnifiedDiff("")).toEqual([]);
  });
});

describe("sideBySide", () => {
  it("pairs a removed run with the added run after it, line by line", () => {
    expect(sideBySide(parseUnifiedDiff(DIFF))).toEqual([
      { kind: "hunk", left: "@@ -1,4 +1,4 @@", right: "@@ -1,4 +1,4 @@" },
      { kind: "context", left: "Welcome to the shop", right: "Welcome to the shop" },
      { kind: "change", left: "Prices from $10", right: "Prices from $12" },
      { kind: "change", left: "Free delivery", right: null },
      { kind: "context", left: "Contact us", right: "Contact us" },
    ]);
  });

  it("shows a pure addition on the right only", () => {
    expect(sideBySide(parseUnifiedDiff("@@ -1 +1,2 @@\n a\n+b"))).toEqual([
      { kind: "hunk", left: "@@ -1 +1,2 @@", right: "@@ -1 +1,2 @@" },
      { kind: "context", left: "a", right: "a" },
      { kind: "change", left: null, right: "b" },
    ]);
  });
});
