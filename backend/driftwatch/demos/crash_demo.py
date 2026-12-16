"""Kill a worker process mid-crawl and watch the crawl finish anyway.

    # terminal 1, from the repo root: the fixture site
    uv run --project backend python -m fixture_site --port 8800
    # terminal 2, from backend/
    uv run python -m driftwatch.demos.crash_demo

1. Starts a crawl of the fixture's /slow-links (six pages that take 1.5 s each).
2. Starts worker A as a separate OS process.
3. As soon as A holds a slow job, kills it (`Popen.kill()`: no cleanup, no
   goodbye, exactly like a crashed machine). Prints the job table: A's jobs are
   stuck `running` with a lease that nobody will renew.
4. Runs worker B in this process. B's reaper waits for A's leases to expire
   (6 s here), puts those jobs back to `pending` with infra_attempts + 1, and B
   finishes the crawl. Prints the job table again.

Short leases (6 s) and timeouts keep the demo quick; the lease rule still holds.
"""

import argparse
import asyncio
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import text

import driftwatch
from driftwatch.config import Settings
from driftwatch.crawl.worker import run_worker, start_crawl
from driftwatch.db import async_session, get_engine, init_engine

DEMO_SETTINGS = {
    "lease_seconds": 6,
    "heartbeat_seconds": 1,
    "fetch_timeout_seconds": 2,
    "max_site_retries": 0,
    "default_domain_delay": 0,
}
BACKEND_DIR = Path(driftwatch.__file__).parent.parent


@dataclass
class CrashSummary:
    crawl_id: int
    killed_job_ids: list[int] = field(default_factory=list)
    finished: bool = False
    seconds: float = 0.0


async def _jobs(crawl_id: int) -> list:
    async with async_session() as s:
        return list(
            (
                await s.execute(
                    text("SELECT id, url, status, worker_id, infra_attempts FROM jobs WHERE crawl_id = :c ORDER BY id"),
                    {"c": crawl_id},
                )
            ).all()
        )


def _table(rows: list) -> str:
    lines = [f"  {'id':>4}  {'status':8}  {'worker':8}  {'infra':>5}  url"]
    lines += [f"  {r.id:>4}  {r.status:8}  {r.worker_id or '-':8}  {r.infra_attempts:>5}  {r.url}" for r in rows]
    return "\n".join(lines)


async def _crawl_finished(crawl_id: int) -> bool:
    async with async_session() as s:
        status = (await s.execute(text("SELECT status FROM crawls WHERE id = :c"), {"c": crawl_id})).scalar_one()
    return status == "finished"


async def run_crash_demo(
    seed_url: str, *, database_url: str, timeout: float = 90, verbose: bool = False
) -> CrashSummary:
    def say(msg: str) -> None:
        if verbose:
            print(msg, flush=True)

    settings = Settings(**DEMO_SETTINGS)
    started = time.monotonic()
    async with async_session() as s:
        crawl_id = await start_crawl(s, seed_url, settings)
        await s.commit()
    summary = CrashSummary(crawl_id)
    say(f"Crawl {crawl_id} of {seed_url} started.")

    env = {**os.environ, "DATABASE_URL": database_url, **{k.upper(): str(v) for k, v in DEMO_SETTINGS.items()}}
    worker_a = subprocess.Popen(
        [sys.executable, "-m", "driftwatch", "worker", "--workers", "2", "--id", "A"],
        cwd=BACKEND_DIR, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        say(f"Worker A started as process {worker_a.pid}. Waiting until it holds a slow job...")
        async with asyncio.timeout(30):
            while not [j for j in await _jobs(crawl_id) if j.status == "running" and "/slow?" in j.url
                       and (j.worker_id or "").startswith("A-")]:
                await asyncio.sleep(0.05)
        worker_a.kill()  # TerminateProcess / SIGKILL: no cleanup runs
        worker_a.wait()
    finally:
        if worker_a.poll() is None:
            worker_a.kill()
            worker_a.wait()

    before = await _jobs(crawl_id)
    summary.killed_job_ids = [j.id for j in before if j.status == "running" and (j.worker_id or "").startswith("A-")]
    say(f"\nKilled worker A. Its jobs are stuck 'running'; nobody renews their {settings.lease_seconds:g} s leases:")
    say(_table(before))

    say("\nStarting worker B in this process. Its reaper requeues A's jobs once their leases expire...")
    stop = asyncio.Event()
    worker_b = asyncio.create_task(run_worker(settings, concurrency=2, worker_id="B", stop=stop))
    try:
        async with asyncio.timeout(timeout):
            while not await _crawl_finished(crawl_id):
                if worker_b.done():
                    await worker_b
                await asyncio.sleep(0.2)
        summary.finished = True
    finally:
        stop.set()
        await worker_b
    summary.seconds = time.monotonic() - started
    say(f"\nCrawl finished in {summary.seconds:.1f} s. infra_attempts = 1 marks the jobs A was holding:")
    say(_table(await _jobs(crawl_id)))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Kill a worker mid-crawl; watch the crawl finish.")
    parser.add_argument("--url", default="http://127.0.0.1:8800/slow-links")
    args = parser.parse_args()
    settings = Settings()

    async def run() -> None:
        init_engine(settings.database_url)
        try:
            await run_crash_demo(args.url, database_url=settings.database_url, verbose=True)
        finally:
            await get_engine().dispose()

    asyncio.run(run())


if __name__ == "__main__":
    main()
