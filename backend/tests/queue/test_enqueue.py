import asyncio

from sqlalchemy import text

from driftwatch.db import async_session
from driftwatch.models import JobKind
from driftwatch.queue.enqueue import enqueue_job, get_or_create_domain

from .helpers import count_jobs, seed_crawl


async def _enqueue(seed, url="http://a.test/x"):
    async with async_session() as s:
        job_id = await enqueue_job(
            s,
            crawl_id=seed.crawl_id,
            domain_id=seed.domain_ids["a.test"],
            url=url,
            normalized_url=url,
            kind=JobKind.page,
            depth=1,
            path_key="a.test/x",
        )
        await s.commit()
        return job_id


async def test_first_enqueue_returns_an_id():
    seed = await seed_crawl()
    assert isinstance(await _enqueue(seed), int)


async def test_duplicate_returns_none():
    seed = await seed_crawl()
    await _enqueue(seed)
    assert await _enqueue(seed) is None
    assert await count_jobs(seed.crawl_id) == 1


async def test_concurrent_enqueue_same_url_one_row():
    seed = await seed_crawl()
    results = await asyncio.gather(*[_enqueue(seed) for _ in range(50)])
    assert sum(r is not None for r in results) == 1
    assert await count_jobs(seed.crawl_id) == 1


async def test_get_or_create_domain_concurrent():
    async def one():
        async with async_session() as s:
            domain_id = await get_or_create_domain(s, "new.test", default_delay=1.0)
            await s.commit()
            return domain_id

    ids = await asyncio.gather(*[one() for _ in range(20)])
    assert len(set(ids)) == 1
    async with async_session() as s:
        n = (await s.execute(text("SELECT count(*) FROM domains WHERE host='new.test'"))).scalar_one()
    assert n == 1
