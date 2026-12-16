import { useEffect, useState } from "react";
import type { Progress } from "../api/types";
import { Icon } from "./Icon";

type Finished = { status: string; health_score: number | null; progress: Progress };

/** A crawl's progress, streamed (GET /api/crawls/{id}/events). The stream is
 *  closed when the crawl finishes and when this panel goes away. */
export function LiveCrawl({ crawlId, onFinished }: { crawlId: number; onFinished?: (result: Finished) => void }) {
  const [progress, setProgress] = useState<Progress | null>(null);
  const [lost, setLost] = useState(false);

  useEffect(() => {
    const source = new EventSource(`/api/crawls/${crawlId}/events`);
    source.addEventListener("progress", (e) => { setLost(false); setProgress(JSON.parse((e as MessageEvent).data)); });
    source.addEventListener("finished", (e) => {
      const result: Finished = JSON.parse((e as MessageEvent).data);
      setProgress(result.progress);
      source.close();
      onFinished?.(result);
    });
    source.addEventListener("error", () => setLost(true)); // EventSource reconnects by itself
    return () => source.close();
    // onFinished is a callback from the parent; re-subscribing when it changes would restart the stream.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [crawlId]);

  const stats: [string, number | undefined][] = [
    ["Pages crawled", progress?.pages_crawled],
    ["Waiting in queue", progress?.queue_size],
    ["Fetching now", progress?.running],
    ["Errors", progress?.errors],
  ];
  return (
    <section aria-live="polite" className="rounded-2xl border border-line bg-paper p-5">
      <div className="mb-4 flex items-center gap-2 text-sm">
        <Icon name="pulse" className="size-4 text-fixed" />
        <span className="font-medium">Crawl {crawlId} is running</span>
        <span className="text-muted">{lost ? "Reconnecting…" : "Updates every second"}</span>
      </div>
      <dl className="grid grid-cols-2 gap-4 sm:grid-cols-4">
        {stats.map(([label, value]) => (
          <div key={label}>
            <dt className="text-xs text-muted">{label}</dt>
            <dd className="m-0 mt-1 text-2xl font-medium">{value ?? "–"}</dd>
          </div>
        ))}
      </dl>
      {progress !== null && progress.dead > 0 && (
        <p className="mt-3 text-sm text-muted">{progress.dead} URL{progress.dead === 1 ? "" : "s"} failed on our side and will be listed separately.</p>
      )}
    </section>
  );
}
