"""Watch the queue survive a worker crash.

    python -m driftwatch.demos.queue_demo --jobs 200 --workers 8 --kill-after 3

Workers are async loops that "fetch" by sleeping. One worker crashes while holding a job: it
stops heartbeating and never completes or releases it. The reaper notices the lease expired,
requeues the job, and another worker finishes it. Requires `alembic upgrade head` on the
configured database.
"""

import argparse
import asyncio
import random
import time
from dataclasses import dataclass

from sqlalchemy import text

from driftwatch.db import async_session
from driftwatch.models import Crawl, CrawlStatus, Domain, JobKind, JobStatus, Site
from driftwatch.queue.claim import ClaimedJob, claim_job
from driftwatch.queue.completion import finalize_idle_crawls
from driftwatch.queue.enqueue import enqueue_job
from driftwatch.queue.lease import complete_job, heartbeat
from driftwatch.queue.reaper import reap_expired

DOMAINS = 5
DOMAIN_DELAY = 0.05


@dataclass
class DemoSummary:
    done: int
    duplicates: int
    requeued: int
    dead: int
    crawl_finished: bool
    seconds: float


class _SimulatedCrash(Exception):
    """Stands in for the process being killed: nothing after it runs, nothing is released."""


async def _seed(jobs: int) -> int:
    async with async_session() as s:
        site = Site(url="http://demo.test", name="demo", interval_seconds=3600)
        s.add(site)
        await s.flush()
        crawl = Crawl(site_id=site.id, status=CrawlStatus.running)
        s.add(crawl)
        domains = [Domain(host=f"demo{i}.test", delay_seconds=DOMAIN_DELAY) for i in range(DOMAINS)]
        s.add_all(domains)
        await s.flush()
        for n in range(jobs):
            d = domains[n % DOMAINS]
            url = f"http://{d.host}/page{n}"
            await enqueue_job(
                s,
                crawl_id=crawl.id,
                domain_id=d.id,
                url=url,
                normalized_url=url,
                kind=JobKind.page,
                depth=1,
                path_key=f"{d.host}/page{n}",
            )
        crawl_id = crawl.id
        await s.commit()
    return crawl_id


async def _heartbeat_loop(job_id: int, worker_id: str, lease_seconds: int, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        async with async_session() as s:
            ok = await heartbeat(s, job_id, worker_id, lease_seconds)
            await s.commit()
        if not ok:
            return


async def _worker(
    n: int,
    lease_seconds: int,
    crash: asyncio.Event | None,
    crash_victim: bool,
    completions: list[int],
    stop: asyncio.Event,
    say,
) -> None:
    worker_id = f"demo-{n}"
    while not stop.is_set():
        async with async_session() as s:
            job: ClaimedJob | None = await claim_job(
                s, worker_id=worker_id, lease_seconds=lease_seconds
            )
        if job is None:
            await asyncio.sleep(0.05)
            continue
        # While we work on the job, a sibling task keeps the lease alive. If this whole process
        # died, the sibling would die with it; that is exactly what the demo simulates below.
        beat = asyncio.create_task(
            _heartbeat_loop(job.id, worker_id, lease_seconds, lease_seconds / 3)
        )
        try:
            await asyncio.sleep(random.uniform(0.1, 0.2))  # the fake "fetch"
            if crash_victim and crash is not None and crash.is_set():
                say(f"!! {worker_id} CRASHES holding job {job.id} (no release, no more heartbeats)")
                raise _SimulatedCrash
            async with async_session() as s:
                ok = await complete_job(s, job.id, worker_id, status=JobStatus.done)
                await s.commit()
            if ok:
                completions.append(job.id)
        except _SimulatedCrash:
            return  # the worker is gone
        finally:
            beat.cancel()  # always stop the heartbeat task, or it would outlive its job


async def _maintenance(stop: asyncio.Event, say) -> None:
    """The reaper and sweeper. In the real system every worker process runs these."""
    while not stop.is_set():
        async with async_session() as s:
            reaped = await reap_expired(s, max_infra_attempts=3)
            finished = await finalize_idle_crawls(s)
            await s.commit()
        if reaped.requeued or reaped.dead:
            say(f"reaper: requeued {reaped.requeued} expired job(s), {reaped.dead} dead")
        if finished:
            say(f"sweeper: crawl {finished[0]} is finished")
            stop.set()
        await asyncio.sleep(0.25)


async def run_demo(
    jobs: int,
    workers: int,
    kill_after: float | None,
    lease_seconds: int = 3,
    verbose: bool = True,
) -> DemoSummary:
    say = print if verbose else (lambda *_: None)
    started = time.monotonic()
    crawl_id = await _seed(jobs)
    stop = asyncio.Event()
    crash = asyncio.Event() if kill_after is not None else None
    completions: list[int] = []
    say(f"crawl {crawl_id}: {jobs} jobs, {DOMAINS} domains, {workers} workers, lease {lease_seconds}s")

    async def progress() -> None:
        while not stop.is_set():
            await asyncio.sleep(1)
            async with async_session() as s:
                rows = await s.execute(
                    text("SELECT status, count(*) FROM jobs WHERE crawl_id=:c GROUP BY status"),
                    {"c": crawl_id},
                )
                say("  " + "  ".join(f"{st}={n}" for st, n in sorted(rows.all())))

    async def trigger_crash() -> None:
        await asyncio.sleep(kill_after)
        crash.set()

    tasks = [
        asyncio.create_task(_worker(n, lease_seconds, crash, n == 0, completions, stop, say))
        for n in range(workers)
    ]
    tasks += [asyncio.create_task(_maintenance(stop, say)), asyncio.create_task(progress())]
    if crash is not None:
        tasks.append(asyncio.create_task(trigger_crash()))
    try:
        await asyncio.wait_for(stop.wait(), timeout=120)
    finally:
        stop.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async with async_session() as s:
        row = (
            await s.execute(
                text(
                    "SELECT count(*) FILTER (WHERE status='done'), "
                    "       count(*) FILTER (WHERE status='dead'), "
                    "       count(*) FILTER (WHERE infra_attempts > 0) "
                    "FROM jobs WHERE crawl_id=:c"
                ),
                {"c": crawl_id},
            )
        ).one()
        status = (
            await s.execute(text("SELECT status FROM crawls WHERE id=:c"), {"c": crawl_id})
        ).scalar_one()
    summary = DemoSummary(
        done=row[0],
        duplicates=len(completions) - len(set(completions)),
        requeued=row[2],
        dead=row[1],
        crawl_finished=status == "finished",
        seconds=time.monotonic() - started,
    )
    say(
        f"\n{summary.done} done, {summary.duplicates} duplicates, {summary.requeued} requeued, "
        f"{summary.dead} dead, in {summary.seconds:.1f}s"
    )
    return summary


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--jobs", type=int, default=200)
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--kill-after", type=float, default=None, help="seconds until one worker crashes")
    p.add_argument("--lease", type=int, default=3)
    a = p.parse_args()
    asyncio.run(run_demo(a.jobs, a.workers, a.kill_after, a.lease))


if __name__ == "__main__":
    main()
