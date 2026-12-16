"""Crawler benchmark (Task 11.1, D27).

    uv run python -m bench.run --pages 1000

Starts the fixture site in its own process (so it never competes with the
workers for this process's CPU), with a generated site of N clean pages under
/gen/{n}, and crawls it:

1. Throughput: with no rate limit, 1, 4 and 16 worker loops. Pages per second
   from crawl start until the crawl is finished, analysis included.
2. Politeness: a smaller crawl with a per-domain delay, checked against the
   fixture's own arrival timestamps (the server's clock, not the workers').

Uses its own database, `driftwatch_bench` on the DATABASE_URL server, created
and migrated on first use. A benchmark must not share its queue: any other
worker on the same database (e.g. the compose `worker` container) would claim
the benchmark's jobs, fetch from somewhere else and skew every number. Each
run is a new crawl of the same site.
"""

import argparse
import asyncio
import os
import socket
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import httpx
from alembic import command
from alembic.config import Config
from sqlalchemy import make_url, text

from driftwatch.config import Settings
from driftwatch.crawl.worker import crawl_until_finished
from driftwatch.db import async_session, get_engine, init_engine
from driftwatch.scheduler import start_crawl

TOLERANCE = 0.01  # seconds of timing noise allowed per check
REPO = Path(__file__).resolve().parents[2]
BENCH_DATABASE = "driftwatch_bench"


async def prepare_database(server_url: str) -> str:
    """Create (if needed) and migrate the benchmark's own database; return its URL."""
    url = make_url(server_url).set(database=BENCH_DATABASE)
    admin = await asyncpg.connect(user=url.username, password=url.password, host=url.host, port=url.port,
                                  database="postgres")
    try:
        if not await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", BENCH_DATABASE):
            await admin.execute(f'CREATE DATABASE "{BENCH_DATABASE}"')
    finally:
        await admin.close()
    bench_url = url.render_as_string(hide_password=False)
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", bench_url)
    # Alembic's env.py calls asyncio.run() itself, so it cannot run on this loop.
    await asyncio.to_thread(command.upgrade, config, "head")
    return bench_url


@dataclass(frozen=True)
class Spacing:
    respected: bool
    min_gap: float
    requests: int


def check_spacing(times: Sequence[float], delay: float, tolerance: float = TOLERANCE) -> Spacing:
    """Did requests to one domain keep the limiter's promise (D12)?

    The limiter reserves slots `delay` apart and lateness never accumulates. A
    request that is late (a stalled worker) can make the gap after it short,
    so "every gap >= delay" is not the promise. The promise, as a server sees it:
      - never three requests inside one delay window, and
      - over the whole crawl, no faster than one per delay (one delay of slack
        for the first request being late).
    """
    t = sorted(times)
    gaps = [b - a for a, b in zip(t, t[1:])]
    if not gaps:
        return Spacing(True, float("inf"), len(t))
    windows = [c - a for a, c in zip(t, t[2:])]
    no_bursts = not windows or min(windows) >= delay - tolerance
    overall = (t[-1] - t[0]) >= (len(t) - 1) * delay - delay - tolerance
    return Spacing(no_bursts and overall, min(gaps), len(t))


@dataclass(frozen=True)
class BenchResult:
    pages: int
    workers: int
    domain_delay: float
    total_seconds: float
    pages_per_second: float
    min_gap_seconds: float
    rate_limit_respected: bool | None  # None: no limit to respect (delay 0)


async def run_benchmark(base_url: str, *, pages: int, workers: int, domain_delay: float) -> BenchResult:
    """Crawl the fixture's generated site (pages 0..pages-1, which must not exceed the
    fixture's size) with `workers` loops and a per-domain delay; time it and check
    the spacing of the requests the fixture received."""
    settings = Settings(default_domain_delay=domain_delay, max_pages=pages + 10)
    seed = f"{base_url}/gen/0"
    netloc = urlsplit(base_url).netloc
    async with httpx.AsyncClient() as client:
        await client.post(f"{base_url}/__reset")

    started = time.perf_counter()
    async with async_session() as session:
        crawl_id = await start_crawl(session, seed, settings)
        # The domain row outlives crawls; set this run's delay on it explicitly.
        await session.execute(text("UPDATE domains SET delay_seconds = :d WHERE host = :h"),
                              {"d": domain_delay, "h": netloc})
        await session.commit()
    await crawl_until_finished(seed, settings, workers=workers, worker_id=f"bench{crawl_id}")
    total = time.perf_counter() - started

    async with async_session() as session:
        crawled = (await session.execute(text(
            "SELECT count(*) FROM page_results WHERE crawl_id = :c AND kind = 'page'"), {"c": crawl_id})).scalar_one()
    async with httpx.AsyncClient() as client:
        arrivals = (await client.get(f"{base_url}/__stats")).json()["requests"].get(netloc, [])
    times = [a["t"] for a in arrivals if a["path"].startswith("/gen/")]
    spacing = check_spacing(times, domain_delay)
    return BenchResult(
        pages=crawled, workers=workers, domain_delay=domain_delay, total_seconds=total,
        pages_per_second=crawled / total, min_gap_seconds=spacing.min_gap,
        rate_limit_respected=spacing.respected if domain_delay > 0 else None,
    )


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_fixture(pages: int) -> tuple[subprocess.Popen, str]:
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "fixture_site", "--port", str(port), "--gen-pages", str(pages)],
        cwd=REPO, env={**os.environ, "PYTHONPATH": str(REPO)},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            httpx.get(f"{base}/__stats", timeout=0.5)
            return proc, base
        except httpx.TransportError:
            time.sleep(0.1)
    proc.kill()
    raise RuntimeError("fixture site did not start")


def _row(r: BenchResult) -> str:
    limit = {True: "yes", False: "NO", None: "n/a"}[r.rate_limit_respected]
    return (f"| {r.pages:>6} | {r.workers:>7} | {r.domain_delay:>5.2f} | {r.total_seconds:>8.1f} | "
            f"{r.pages_per_second:>9.1f} | {r.min_gap_seconds * 1000:>11.1f} | {limit:>9} |")


async def main_async(args: argparse.Namespace) -> int:
    init_engine(await prepare_database(Settings().database_url))
    proc, base = _start_fixture(max(args.pages, args.polite_pages))
    results = []
    try:
        print(f"Fixture site with {max(args.pages, args.polite_pages)} generated pages at {base}\n")
        print("|  pages | workers | delay | total s | pages/s | min gap ms | limit ok |")
        print("|-------:|--------:|------:|--------:|--------:|-----------:|---------:|")
        for workers in args.workers:
            r = await run_benchmark(base, pages=args.pages, workers=workers, domain_delay=0)
            results.append(r)
            print(_row(r), flush=True)
        r = await run_benchmark(base, pages=args.polite_pages, workers=max(args.workers), domain_delay=args.delay)
        results.append(r)
        print(_row(r), flush=True)
    finally:
        proc.terminate()
        await get_engine().dispose()
    polite = results[-1]
    print(f"\nrate limit respected: {'yes' if polite.rate_limit_respected else 'NO'} "
          f"({polite.pages} requests at one per {args.delay}s; min gap {polite.min_gap_seconds * 1000:.1f} ms)")
    return 0 if polite.rate_limit_respected else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark the Driftwatch crawler against the fixture site")
    parser.add_argument("--pages", type=int, default=1000, help="pages per throughput run")
    parser.add_argument("--workers", type=lambda s: [int(x) for x in s.split(",")], default=[1, 4, 16],
                        help="worker loop counts to compare, e.g. 1,4,16")
    parser.add_argument("--delay", type=float, default=0.02, help="per-domain delay for the politeness run")
    parser.add_argument("--polite-pages", type=int, default=200, help="pages in the politeness run")
    sys.exit(asyncio.run(main_async(parser.parse_args())))


if __name__ == "__main__":
    main()
