import { describe, expect, it } from "vitest";
import { formatInterval, formatRelativeTime } from "./time";

const now = new Date("2026-12-17T12:00:00Z");
const ago = (seconds: number) => new Date(now.getTime() - seconds * 1000).toISOString();

describe("formatRelativeTime", () => {
  it.each([
    [10, "just now"],
    [59, "just now"],
    [60, "1 min ago"],
    [5 * 60, "5 min ago"],
    [3 * 3600, "3 h ago"],
    [2 * 86400, "2 d ago"],
    [-30, "just now"], // clock skew: a time slightly in the future
  ])("%i s ago is %s", (seconds, expected) => {
    expect(formatRelativeTime(ago(seconds), now)).toBe(expected);
  });
});

describe("formatInterval", () => {
  it.each([
    [24, "Every day"],
    [6, "Every 6 hours"],
    [1, "Every hour"],
    [0.5, "Every 30 minutes"],
    [168, "Every 7 days"],
  ])("%f h is %s", (hours, expected) => {
    expect(formatInterval(hours)).toBe(expected);
  });
});
