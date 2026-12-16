"""Scheduler: due sites get exactly one crawl, however many schedulers run (Task 9.1, D23)."""

import asyncio

import pytest
from sqlalchemy import text

from driftwatch.config import Settings
from driftwatch.db import async_session
from driftwatch.scheduler import add_site, run_scheduler, schedule_due_sites, trigger_now

pytestmark = pytest.mark.usefixtures("clean_db")
SETTINGS = Settings(default_domain_delay=0)


async def new_site(url: str = "http://a.test/", *, hours: float = 6, enabled: bool = True) -> int:
    async with async_session() as s:
        site = await add_site(s, url, interval_seconds=int(hours * 3600), enabled=enabled)
        await s.commit()
    return site.id


async def schedule() -> list[int]:
    async with async_session() as s:
        created = await schedule_due_sites(s, SETTINGS)
        await s.commit()
    return created


async def query(sql: str, **params) -> list:
    async with async_session() as s:
        rows = list((await s.execute(text(sql), params)).all())
        await s.commit()
    return rows


async def test_due_site_gets_crawl_and_seed_job():
    site_id = await new_site()
    [crawl_id] = await schedule()
    crawls = await query("SELECT site_id, status, internal_netlocs FROM crawls")
    assert [(c.site_id, c.status, c.internal_netlocs) for c in crawls] == [(site_id, "running", ["a.test"])]
    jobs = await query("SELECT crawl_id, url, depth, status FROM jobs")
    assert [(j.crawl_id, j.url, j.depth, j.status) for j in jobs] == [(crawl_id, "http://a.test/", 0, "pending")]


async def test_site_with_running_crawl_skipped():
    await new_site()
    await schedule()
    assert await schedule() == []
    assert len(await query("SELECT id FROM crawls")) == 1


async def test_not_due_site_skipped():
    await new_site(hours=6)
    await schedule()
    await query("UPDATE crawls SET status = 'finished', started_at = now() - interval '1 hour' RETURNING id")
    assert await schedule() == []  # finished an hour ago; interval is 6 hours
    await query("UPDATE crawls SET started_at = now() - interval '7 hours' RETURNING id")
    assert len(await schedule()) == 1  # now it is due again


async def test_disabled_site_never_scheduled():
    await new_site(enabled=False)
    assert await schedule() == []


async def test_ten_concurrent_schedulers_one_crawl():
    for i in range(3):
        await new_site(f"http://s{i}.test/")
    results = await asyncio.gather(*(schedule() for _ in range(10)))
    assert sorted(len(r) for r in results).count(0) >= 7  # most schedulers found nothing left to do
    assert sum(len(r) for r in results) == 3  # one crawl per site in total
    assert len(await query("SELECT id FROM crawls")) == 3
    assert len(await query("SELECT id FROM jobs")) == 3


async def test_trigger_now_returns_running_crawl():
    site_id = await new_site()
    async with async_session() as s:
        first = await trigger_now(s, site_id, SETTINGS)
        await s.commit()
    async with async_session() as s:
        second = await trigger_now(s, site_id, SETTINGS)
        await s.commit()
    assert first == (first[0], True) and second == (first[0], False)


async def test_trigger_now_ignores_the_interval_and_enabled():
    # "Crawl now" is an explicit request: it runs even if the site is not due or paused.
    site_id = await new_site(enabled=False)
    async with async_session() as s:
        _, created = await trigger_now(s, site_id, SETTINGS)
        await s.commit()
    assert created


async def test_trigger_unknown_site_raises():
    async with async_session() as s:
        with pytest.raises(LookupError):
            await trigger_now(s, 999, SETTINGS)


async def test_add_site_rejects_an_uncrawlable_url():
    async with async_session() as s:
        with pytest.raises(ValueError):
            await add_site(s, "ftp://a.test/", interval_seconds=3600)


async def test_scheduler_loop_starts_due_crawls():
    await new_site()
    stop = asyncio.Event()
    loop = asyncio.create_task(run_scheduler(SETTINGS.model_copy(update={"scheduler_interval_seconds": 0.05}), stop))
    async with asyncio.timeout(5):
        while not await query("SELECT id FROM crawls"):
            await asyncio.sleep(0.02)
    stop.set()
    await loop


async def test_scheduler_racing_an_uncommitted_crawl_skips_the_site():
    # The race the partial unique index exists for, made deterministic: scheduler A
    # has inserted a crawl but not committed. B's due check cannot see it yet, so
    # B's insert waits on the index; when A commits, B must skip, not fail.
    await new_site()
    async with async_session() as a:
        assert len(await schedule_due_sites(a, SETTINGS)) == 1
        b = asyncio.create_task(schedule())
        await asyncio.sleep(0.5)
        assert not b.done()  # blocked on A's uncommitted row
        await a.commit()
    assert await asyncio.wait_for(b, 5) == []
    assert len(await query("SELECT id FROM crawls")) == 1
