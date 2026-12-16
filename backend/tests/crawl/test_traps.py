"""Crawl-trap protection (D10). A trap is a site that can generate unbounded URLs
(a calendar with "next month" forever, ever-deeper paths, endless query
combinations). Every rule here caps the crawl at a known, bounded size."""

import pytest
from sqlalchemy import select

from driftwatch.config import Settings
from driftwatch.crawl.normalize import normalize_url, path_key
from driftwatch.crawl.traps import TrapReason, admit, check_static
from driftwatch.models import Crawl, JobKind
from driftwatch.queue.enqueue import enqueue_job
from tests.queue.helpers import count_jobs, seed_crawl

HOST = "e.test"


def static(url: str, depth: int = 1) -> TrapReason | None:
    return check_static(url, depth, max_depth=10, max_url_length=2000)


# --- static rules (pure) ---------------------------------------------------


def test_trap_settings_defaults():
    s = Settings()
    assert (s.max_depth, s.max_url_length, s.max_pages, s.max_query_variants) == (10, 2000, 500, 20)


def test_depth_limit():
    assert static("http://e.test/a", depth=10) is None
    assert static("http://e.test/a", depth=11) is TrapReason.too_deep


def test_url_length_limit():
    base = "http://e.test/"
    assert static(base + "a" * (2000 - len(base))) is None
    assert static(base + "a" * (2001 - len(base))) is TrapReason.too_long


@pytest.mark.parametrize(
    "path",
    [
        "/a/b/a/b/a/b",  # a repeating pair, as relative links on a misconfigured site produce
        "/x/a/y/a/z/a",  # one segment three times, not adjacent
        "/a/a/a",
    ],
)
def test_repeating_segment_pairs_detected(path):
    assert static("http://e.test" + path) is TrapReason.repeating_segments


@pytest.mark.parametrize("path", ["/a/b/a/b", "/2026/01/01", "/docs/a/docs/b?x=a/a/a"])
def test_twice_is_not_a_trap(path):
    assert static("http://e.test" + path) is None


# --- admission (database-backed) -------------------------------------------


async def enqueue(session, seed, url: str, depth: int = 1) -> int | None:
    return await enqueue_job(
        session,
        crawl_id=seed.crawl_id,
        domain_id=seed.domain_ids[HOST],
        url=url,
        normalized_url=url,
        kind=JobKind.page,
        depth=depth,
        path_key=path_key(url),
    )


async def crawl_to_exhaustion(session, seed, settings: Settings) -> TrapReason:
    """Follow the fixture calendar's "next month" link until admission says stop."""
    year, month, depth = 2020, 1, 0
    while True:
        url = normalize_url(f"http://{HOST}/calendar/{year}/{month:02d}")
        reason = await admit(session, crawl_id=seed.crawl_id, normalized_url=url, depth=depth, settings=settings)
        if reason is not None:
            return reason
        await enqueue(session, seed, url, depth)
        year, month, depth = (year + 1, 1, depth + 1) if month == 12 else (year, month + 1, depth + 1)


async def test_calendar_trap_stopped_by_depth(session):
    seed = await seed_crawl(HOST)
    reason = await crawl_to_exhaustion(session, seed, Settings())
    await session.commit()
    assert reason is TrapReason.too_deep
    assert await count_jobs(seed.crawl_id) == 11  # depths 0..10


async def test_calendar_trap_stopped_by_page_cap(session):
    seed = await seed_crawl(HOST)
    reason = await crawl_to_exhaustion(session, seed, Settings(max_depth=1000, max_pages=30))
    await session.commit()
    assert reason is TrapReason.page_cap
    assert await count_jobs(seed.crawl_id) == 30


async def test_query_variant_cap(session):
    seed = await seed_crawl(HOST)
    settings = Settings()
    await enqueue(session, seed, f"http://{HOST}/search")  # no query: not a variant
    for i in range(20):
        url = f"http://{HOST}/search?q={i}"
        assert await admit(session, crawl_id=seed.crawl_id, normalized_url=url, depth=1, settings=settings) is None
        await enqueue(session, seed, url)

    async def check(url: str) -> TrapReason | None:
        return await admit(session, crawl_id=seed.crawl_id, normalized_url=url, depth=1, settings=settings)

    assert await check(f"http://{HOST}/search?q=20") is TrapReason.query_variants
    # The same URL again is a duplicate, which the unique constraint handles, not a trap.
    assert await check(f"http://{HOST}/search?q=5") is None
    # Other paths have their own budget.
    assert await check(f"http://{HOST}/other?q=1") is None


async def test_page_cap_marks_crawl_capped(session):
    seed = await seed_crawl(HOST)
    settings = Settings(max_pages=5)
    for i in range(5):
        await enqueue(session, seed, f"http://{HOST}/p{i}")

    async def check(url: str) -> TrapReason | None:
        return await admit(session, crawl_id=seed.crawl_id, normalized_url=url, depth=1, settings=settings)

    # A URL already in the crawl is a duplicate, not a reason to mark it capped.
    assert await check(f"http://{HOST}/p0") is None
    assert not (await session.execute(select(Crawl.capped).where(Crawl.id == seed.crawl_id))).scalar_one()

    assert await check(f"http://{HOST}/p5") is TrapReason.page_cap
    assert (await session.execute(select(Crawl.capped).where(Crawl.id == seed.crawl_id))).scalar_one()
