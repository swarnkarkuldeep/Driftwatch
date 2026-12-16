"""The per-domain rate limit holds across worker processes, back-off and robots.txt (D3, D12).

Measured where it matters: the fixture *server* records when each request
arrived, with its own clock. Every request counts: pages, robots.txt, retries,
redirect hops, re-queued jobs.
"""

import asyncio
from collections.abc import Sequence

import httpx
import pytest
from sqlalchemy import text

from driftwatch.config import Settings
from driftwatch.crawl.worker import run_worker, start_crawl
from driftwatch.db import async_session
from fixture_site.app import create_app
from tests.conftest import serve_in_thread

pytestmark = pytest.mark.usefixtures("clean_db")
# The limiter spaces slot *reservations* (database clock) at least one delay apart.
# A request leaves some time after its slot: a DB round trip, plus however long
# the event loop is busy (we measured stalls of 20-100 ms here, more under the
# whole suite; the fixture server shares this process and its GIL). A late request
# shortens the gap to the next one and lengthens the gap before it: the lateness
# never accumulates. The server's clock also ticks every ~15.6 ms on Windows. (D12)
TOLERANCE = 0.05


def assert_spaced(times: Sequence[float], delay: float) -> None:
    """What the limiter guarantees, as seen by the server (D12):
    - no three requests inside one delay window (holds while stalls stay under a delay);
    - nearly every gap is at least the delay (each short gap needs a stalled request).
    """
    t = sorted(times)
    pairs = [c - a for a, c in zip(t, t[2:])]
    assert min(pairs) >= delay - TOLERANCE, f"three requests within {min(pairs):.3f}s"
    g = sorted(gaps(t))
    assert g[len(g) // 10] >= delay - TOLERANCE, f"more than 10% of gaps short: {g[:5]}"


def gaps(timestamps: Sequence[float]) -> list[float]:
    ordered = sorted(timestamps)
    return [b - a for a, b in zip(ordered, ordered[1:])]


async def arrivals(base: str) -> list[dict]:
    async with httpx.AsyncClient() as c:
        stats = (await c.get(f"{base}/__stats")).json()["requests"]
    return stats[httpx.URL(base).netloc.decode()]


async def crawl_with_two_workers(seed: str, settings: Settings, timeout: float = 120) -> None:
    """Two independent worker task sets, as two processes would be, sharing only the database."""
    async with async_session() as s:
        crawl_id = await start_crawl(s, seed, settings)
        await s.commit()
    stop = asyncio.Event()
    workers = [
        asyncio.create_task(run_worker(settings, concurrency=4, worker_id=name, stop=stop)) for name in ("A", "B")
    ]
    try:
        async with asyncio.timeout(timeout):
            while True:
                async with async_session() as s:
                    status = (await s.execute(text("SELECT status FROM crawls WHERE id = :c"), {"c": crawl_id})).scalar_one()
                if status == "finished":
                    break
                await asyncio.sleep(0.1)
    finally:
        stop.set()
        await asyncio.gather(*workers)


def test_gaps():
    assert gaps([3.0, 1.0, 1.5]) == [0.5, 1.5]


def test_assert_spaced_allows_one_late_request_but_not_bursts():
    on_time = [0.3 * i for i in range(20)]
    one_late = [*on_time[:10], 0.3 * 10 + 0.28, *on_time[11:]]  # one stall: one 20 ms gap
    assert_spaced(one_late, 0.3)
    burst = [*on_time[:10], 3.0, 3.01, 3.02, *on_time[11:]]  # three in one window: a real violation
    with pytest.raises(AssertionError):
        assert_spaced(burst, 0.3)
    every_other_short = [x for i in range(10) for x in (0.6 * i, 0.6 * i + 0.05)]
    with pytest.raises(AssertionError):
        assert_spaced(every_other_short, 0.3)  # pairs: the limiter would be broken, not stalled


async def test_three_workers_never_beat_the_domain_delay(fixture_server):
    settings = Settings(default_domain_delay=0.3, max_pages=30, retry_backoff_base_seconds=0.05)
    await crawl_with_two_workers(f"{fixture_server}/", settings)
    times = [a["t"] for a in await arrivals(fixture_server)]
    assert len(times) >= 25
    assert_spaced(times, 0.3)


async def test_gap_doubles_after_429(fixture_server):
    # /ratelimited-links lists /ratelimited first, then eight fast pages: the 429
    # comes early and enough healthy responses follow for the delay to relax.
    settings = Settings(default_domain_delay=0.3, retry_backoff_base_seconds=0.05)
    await crawl_with_two_workers(f"{fixture_server}/ratelimited-links", settings)
    log = sorted(await arrivals(fixture_server), key=lambda a: a["t"])
    first_429 = next(i for i, a in enumerate(log) if a["path"] == "/ratelimited")
    after = gaps([a["t"] for a in log[first_429:]])
    assert after[0] >= 2 * 0.3 - TOLERANCE  # the domain backed off (x2) right after the 429
    assert any(g < 2 * 0.3 for g in after[1:])  # and relaxed again after healthy responses
    assert_spaced([a["t"] for a in log], 0.3)  # never below the base


async def test_crawl_delay_from_robots_is_the_floor():
    settings = Settings(default_domain_delay=0.1, max_pages=12, retry_backoff_base_seconds=0.05)
    with serve_in_thread(create_app(crawl_delay=0.5)) as base:
        await crawl_with_two_workers(f"{base}/", settings)
        times = [a["t"] for a in await arrivals(base)]
    assert len(times) >= 10
    assert_spaced(times, 0.5)  # robots.txt asked for 0.5 s; our 0.1 s is only a floor
