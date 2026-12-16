"""Deleting a site (D29): everything it owns goes, in one transaction; shared
domain rows stay; a worker mid-job and a scheduler mid-tick cannot resurrect it."""

import asyncio

import pytest
from sqlalchemy import text

from driftwatch.analysis.finish import analyze_finished_crawl
from driftwatch.config import Settings
from driftwatch.db import async_session
from driftwatch.models import Crawl, CrawlStatus, JobKind, JobStatus, PageResult, Site
from driftwatch.queue.claim import claim_job
from driftwatch.queue.lease import complete_job, heartbeat
from driftwatch.scheduler import add_site, delete_site, schedule_due_sites
from tests.analysis.helpers import add_result
from tests.queue.helpers import add_jobs, seed_crawl

pytestmark = pytest.mark.usefixtures("clean_db")
SETTINGS = Settings(default_domain_delay=0)
SITE_TABLES = ["crawls", "jobs", "page_results", "findings", "content_snapshots", "ssl_checks"]


async def count(table: str, where: str = "true", **params) -> int:
    async with async_session() as s:
        return (await s.execute(text(f"SELECT count(*) FROM {table} WHERE {where}"), params)).scalar_one()


async def delete(site_id: int) -> bool:
    async with async_session() as s:
        deleted = await delete_site(s, site_id)
        await s.commit()
    return deleted


async def rich_finished_crawl():
    """A site with one finished crawl holding a row in every table a crawl owns."""
    seed = await seed_crawl()
    await add_result(seed, "/a", title=None)  # a job, a page result, and (below) a finding
    async with async_session() as s:
        await s.execute(text(
            "INSERT INTO content_snapshots (site_id, crawl_id, url, content_hash, text) "
            "VALUES (:s, :c, 'http://a.test/a', 'h', 'text')"), {"s": seed.site_id, "c": seed.crawl_id})
        await s.execute(text("INSERT INTO ssl_checks (crawl_id, host) VALUES (:c, 'a.test')"), {"c": seed.crawl_id})
        await analyze_finished_crawl(s, seed.crawl_id)
        await s.execute(text("UPDATE crawls SET status = 'finished' WHERE id = :c"), {"c": seed.crawl_id})
        await s.commit()
    return seed


async def assert_nothing_left(site_id: int, crawl_ids: list[int]) -> None:
    assert await count("sites", "id = :s", s=site_id) == 0
    assert await count("content_snapshots", "site_id = :s", s=site_id) == 0
    for table in SITE_TABLES:
        column = "id" if table == "crawls" else "crawl_id"
        assert await count(table, f"{column} = ANY(:c)", c=crawl_ids) == 0, table


async def test_delete_site_with_no_crawls():
    async with async_session() as s:
        site = await add_site(s, "http://a.test/")
        await s.commit()
    assert await delete(site.id) is True
    assert await count("sites") == 0


async def test_delete_unknown_site_is_false():
    assert await delete(999) is False


async def test_delete_site_with_finished_crawl_removes_all_its_rows():
    seed = await rich_finished_crawl()
    assert await count("findings", "crawl_id = :c", c=seed.crawl_id) == 1
    assert await delete(seed.site_id) is True
    await assert_nothing_left(seed.site_id, [seed.crawl_id])


async def test_shared_domain_and_other_sites_survive():
    seed = await rich_finished_crawl()
    # Another site whose crawl fetched pages on the same domain (e.g. it links there).
    async with async_session() as s:
        other = Site(url="http://b.test/", name="b.test", interval_seconds=3600)
        s.add(other)
        await s.flush()
        other_crawl = Crawl(site_id=other.id, status=CrawlStatus.running)
        s.add(other_crawl)
        await s.execute(text("UPDATE domains SET robots_txt = 'User-agent: *', robots_fetched_at = now() "
                             "WHERE id = :d"), {"d": seed.domain_ids["a.test"]})
        await s.commit()
    await add_jobs(type(seed)(other_crawl.id, other.id, seed.domain_ids), "a.test", 2)

    await delete(seed.site_id)
    assert await count("domains", "id = :d AND robots_txt IS NOT NULL", d=seed.domain_ids["a.test"]) == 1
    assert await count("sites", "id = :s", s=other.id) == 1
    assert await count("jobs", "crawl_id = :c", c=other_crawl.id) == 2


async def test_delete_during_running_crawl_fences_out_the_worker():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 3)
    async with async_session() as s:
        job = await claim_job(s, worker_id="w1", lease_seconds=60)
    assert job is not None  # w1 is now "mid-fetch" on this job

    assert await delete(seed.site_id) is True

    # The worker comes back with its result, exactly as process_job does.
    async with async_session() as s:
        assert await heartbeat(s, job.id, "w1", 60) is False  # its lease is gone: stop working
        assert await complete_job(s, job.id, "w1", status=JobStatus.done) is False  # fenced out
        await s.commit()
    async with async_session() as s:
        assert await claim_job(s, worker_id="w2", lease_seconds=60) is None  # nothing left to claim
    await assert_nothing_left(seed.site_id, [seed.crawl_id])


async def test_delete_waits_for_a_worker_already_writing_then_removes_its_rows():
    # The other order: the worker's result transaction is open when the delete starts.
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1)
    async with async_session() as s:
        job = await claim_job(s, worker_id="w1", lease_seconds=60)
    async with async_session() as w:
        assert await complete_job(w, job.id, "w1", status=JobStatus.done)
        w.add(PageResult(job_id=job.id, crawl_id=seed.crawl_id, url=job.url, final_url=job.url,
                         kind=JobKind.page, outcome="ok", status_code=200))
        await w.flush()
        deleting = asyncio.create_task(delete(seed.site_id))
        await asyncio.sleep(0.5)
        assert not deleting.done()  # blocked on the worker's locks
        await w.commit()
    assert await asyncio.wait_for(deleting, 5) is True
    await assert_nothing_left(seed.site_id, [seed.crawl_id])


async def test_scheduler_racing_a_delete_skips_that_site_and_schedules_the_others():
    async with async_session() as s:
        doomed = await add_site(s, "http://a.test/", interval_seconds=3600)
        kept = await add_site(s, "http://b.test/", interval_seconds=3600)
        await s.commit()
    async with async_session() as d:
        assert await delete_site(d, doomed.id)  # not committed: the site still exists for others

        async def tick() -> list[int]:
            async with async_session() as s:
                created = await schedule_due_sites(s, SETTINGS)
                await s.commit()
            return created

        scheduler = asyncio.create_task(tick())
        await asyncio.sleep(0.5)
        assert not scheduler.done()  # it saw the site as due and is waiting on its row
        await d.commit()
    created = await asyncio.wait_for(scheduler, 5)
    assert len(created) == 1  # the kept site was still scheduled in the same tick
    rows = await count("crawls", "site_id = :s", s=kept.id), await count("crawls", "site_id = :s", s=doomed.id)
    assert rows == (1, 0)
