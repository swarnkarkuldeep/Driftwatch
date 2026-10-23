import asyncio

import pytest
from sqlalchemy import text

from driftwatch.db import async_session
from driftwatch.models import JobStatus
from driftwatch.queue.claim import claim_job
from driftwatch.queue.completion import finalize_idle_crawls, finalize_if_idle
from driftwatch.queue.lease import complete_job

from .helpers import add_jobs, seed_crawl


async def _crawl_row(crawl_id):
    async with async_session() as s:
        q = text("SELECT status, finished_at FROM crawls WHERE id = :c")
        return (await s.execute(q, {"c": crawl_id})).one()


async def _finalize(crawl_id) -> bool:
    async with async_session() as s:
        ok = await finalize_if_idle(s, crawl_id)
        await s.commit()
        return ok


@pytest.mark.parametrize("open_status", [JobStatus.pending, JobStatus.running])
async def test_not_finalized_with_open_jobs(open_status):
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1, status=JobStatus.done, prefix="d")
    await add_jobs(seed, "a.test", 1, status=open_status, prefix="o")
    assert await _finalize(seed.crawl_id) is False
    assert (await _crawl_row(seed.crawl_id)).status == "running"


async def test_every_terminal_state_counts_as_finished():
    seed = await seed_crawl()
    for st in (JobStatus.done, JobStatus.failed, JobStatus.dead, JobStatus.skipped):
        await add_jobs(seed, "a.test", 1, status=st, prefix=st.value)
    assert await _finalize(seed.crawl_id) is True
    row = await _crawl_row(seed.crawl_id)
    assert row.status == "finished" and row.finished_at is not None


async def test_crawl_with_no_jobs_is_not_finalized():
    """'No open jobs' is trivially true for an empty crawl; it must not end before it starts."""
    seed = await seed_crawl()
    assert await _finalize(seed.crawl_id) is False
    assert await finalize_idle_crawls_committed() == []


async def finalize_idle_crawls_committed() -> list[int]:
    async with async_session() as s:
        ids = await finalize_idle_crawls(s)
        await s.commit()
        return ids


async def test_exactly_one_finalizer():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 3, status=JobStatus.done)
    results = await asyncio.gather(*[_finalize(seed.crawl_id) for _ in range(10)])
    assert results.count(True) == 1


async def test_sweeper_finalizes_idle_crawl_once():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 2, status=JobStatus.done)
    assert await finalize_idle_crawls_committed() == [seed.crawl_id]
    assert await finalize_idle_crawls_committed() == []


async def test_concurrent_last_two_completions_then_sweep():
    """Two workers finish the last two jobs at the same moment. Each may or may not notice the
    crawl is done; either way exactly one finalization happens, at the latest in the sweep."""
    seed = await seed_crawl(["a.test", "b.test"])
    await add_jobs(seed, "a.test", 1)
    await add_jobs(seed, "b.test", 1)
    jobs = []
    for w in ("w1", "w2"):
        async with async_session() as s:
            jobs.append((w, await claim_job(s, worker_id=w, lease_seconds=60)))
    assert all(j is not None for _, j in jobs)

    async def finish(worker, job):
        async with async_session() as s:
            assert await complete_job(s, job.id, worker, status=JobStatus.done)
            await s.commit()
        return await _finalize(seed.crawl_id)

    opportunistic = await asyncio.gather(*[finish(w, j) for w, j in jobs])
    swept = await finalize_idle_crawls_committed()

    assert opportunistic.count(True) + len(swept) == 1
    assert (await _crawl_row(seed.crawl_id)).status == "finished"
