import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LiveCrawl } from "./LiveCrawl";

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  listeners: Record<string, ((e: MessageEvent) => void)[]> = {};
  closed = false;
  constructor(public url: string) { FakeEventSource.instances.push(this); }
  addEventListener(name: string, fn: (e: MessageEvent) => void) { (this.listeners[name] ??= []).push(fn); }
  close() { this.closed = true; }
  emit(name: string, data: unknown) {
    for (const fn of this.listeners[name] ?? []) fn(new MessageEvent(name, { data: JSON.stringify(data) }));
  }
}

const progress = { pages_crawled: 12, queue_size: 30, running: 4, errors: 1, dead: 0 };

beforeEach(() => {
  FakeEventSource.instances = [];
  vi.stubGlobal("EventSource", FakeEventSource);
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe("LiveCrawl", () => {
  it("shows progress events from the crawl's stream", () => {
    render(<LiveCrawl crawlId={7} />);
    const [source] = FakeEventSource.instances;
    expect(source.url).toBe("/api/crawls/7/events");
    act(() => source.emit("progress", progress));
    expect(screen.getByText("12")).toBeTruthy();
    expect(screen.getByText("30")).toBeTruthy();
  });

  it("closes its EventSource on unmount", () => {
    const { unmount } = render(<LiveCrawl crawlId={7} />);
    const [source] = FakeEventSource.instances;
    expect(source.closed).toBe(false);
    unmount();
    expect(source.closed).toBe(true);
  });

  it("closes the stream on finished and reports it", () => {
    const onFinished = vi.fn();
    render(<LiveCrawl crawlId={7} onFinished={onFinished} />);
    const [source] = FakeEventSource.instances;
    act(() => source.emit("finished", { status: "finished", health_score: 91, progress }));
    expect(source.closed).toBe(true);
    expect(onFinished).toHaveBeenCalledWith(expect.objectContaining({ health_score: 91 }));
  });
});
