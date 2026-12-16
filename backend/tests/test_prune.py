"""Pruning old crawls (D30): keep the newest N finished crawls per site, never fewer than 2."""

import pytest
from pydantic import ValidationError
from sqlalchemy import text

from driftwatch.analysis.finish import analyze_finished_crawl
from driftwatch.config import Settings
from driftwatch.db import async_session
from driftwatch.queue.prune import prune_old_crawls
from tests.analysis.helpers import add_result, next_crawl, seed_crawl

pytestmark = pytest.mark.usefixtures("clean_db")


async def finish(seed) -> None:
    async with async_session() as s:
        await analyze_finished_crawl(s, seed.crawl_id)
        await s.execute(text("UPDATE crawls SET status = 'finished' WHERE id = :c"), {"c": seed.crawl_id})
        await s.commit()


async def crawls_of(site_id: int) -> list[tuple[int, str]]:
    async with async_session() as s:
        rows = await s.execute(text("SELECT id, status FROM crawls WHERE site_id = :s ORDER BY id"), {"s": site_id})
        return [(r.id, r.status) for r in rows]


async def prune(keep: int) -> int:
    async with async_session() as s:
        deleted = await prune_old_crawls(s, keep=keep)
        await s.commit()
    return deleted


async def site_with_finished_crawls(n: int, host: str = "a.test", *, domain_ids: dict | None = None):
    seed = await seed_crawl(host)
    seed.domain_ids.update(domain_ids or {})  # add_result files pages under a.test
    ids = []
    for i in range(n):
        if i:
            seed = await next_crawl(seed)
        await add_result(seed, "/a", title=None)
        await finish(seed)
        ids.append(seed.crawl_id)
    return seed, ids


async def test_keeps_newest_n_finished_and_the_running_crawl():
    seed, ids = await site_with_finished_crawls(5)
    seed = await next_crawl(seed)  # a 6th crawl, still running
    assert await prune(keep=3) == 2
    assert await crawls_of(seed.site_id) == [(i, "finished") for i in ids[2:]] + [(seed.crawl_id, "running")]
    async with async_session() as s:
        left = (await s.execute(text("SELECT count(*) FROM page_results WHERE crawl_id = ANY(:c)"),
                                {"c": ids[:2]})).scalar_one()
    assert left == 0  # their rows went with them (cascade)


async def test_each_site_is_pruned_on_its_own():
    a, a_ids = await site_with_finished_crawls(4, "a.test")
    b, b_ids = await site_with_finished_crawls(2, "b.test", domain_ids=a.domain_ids)
    assert await prune(keep=2) == 2
    assert [i for i, _ in await crawls_of(a.site_id)] == a_ids[2:]
    assert [i for i, _ in await crawls_of(b.site_id)] == b_ids


async def test_nothing_to_prune_is_a_no_op():
    await site_with_finished_crawls(2)
    assert await prune(keep=10) == 0


async def test_keep_below_two_is_refused():
    # The comparison needs the previous crawl and the slowness baseline needs history.
    with pytest.raises(ValidationError):
        Settings(keep_last_n_crawls_per_site=1)
    with pytest.raises(ValueError):
        await prune(keep=1)


async def test_comparison_survives_pruning_of_the_crawl_that_found_it():
    # Crawl 1 finds a problem on /a. Crawls 2 and 3 do not reach /a, so it is carried
    # as unverified into their own rows (D21). Pruning to 2 deletes crawl 1, the one
    # that found it. Crawl 4 rechecks /a: the problem is still reported as fixed.
    seed = await seed_crawl()
    await add_result(seed, "/a", title=None)
    await finish(seed)
    for _ in range(2):
        seed = await next_crawl(seed)
        await add_result(seed, "/other")
        await finish(seed)
    assert await prune(keep=2) == 1
    seed = await next_crawl(seed)
    await add_result(seed, "/a")
    await finish(seed)
    async with async_session() as s:
        rows = (await s.execute(text("SELECT type, status FROM findings WHERE crawl_id = :c"),
                                {"c": seed.crawl_id})).all()
    assert [(r.type, r.status) for r in rows] == [("missing_title", "fixed")]


async def test_worker_maintenance_loop_prunes():
    import asyncio

    from driftwatch.crawl.worker import run_worker

    seed, ids = await site_with_finished_crawls(4)
    settings = Settings(keep_last_n_crawls_per_site=2, heartbeat_seconds=0.1, default_domain_delay=0)
    stop = asyncio.Event()
    worker = asyncio.create_task(run_worker(settings, concurrency=1, worker_id="prune-test", stop=stop))
    try:
        async with asyncio.timeout(5):
            while len(await crawls_of(seed.site_id)) > 2:
                await asyncio.sleep(0.05)
    finally:
        stop.set()
        await worker
    assert [i for i, _ in await crawls_of(seed.site_id)] == ids[2:]
