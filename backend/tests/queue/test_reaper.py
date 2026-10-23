import asyncio

from sqlalchemy import text

from driftwatch.db import async_session
from driftwatch.models import JobStatus
from driftwatch.queue.claim import claim_job
from driftwatch.queue.reaper import ReapResult, reap_expired

from .helpers import add_jobs, job_row, seed_crawl


async def _claim(worker="w1", lease=60):
    async with async_session() as s:
        return await claim_job(s, worker_id=worker, lease_seconds=lease)


async def _expire(job_id: int):
    async with async_session() as s:
        await s.execute(
            text("UPDATE jobs SET lease_expires_at = now() - interval '1 second' WHERE id = :i"),
            {"i": job_id},
        )
        await s.commit()


async def _reap(max_attempts=3) -> ReapResult:
    async with async_session() as s:
        result = await reap_expired(s, max_infra_attempts=max_attempts)
        await s.commit()
        return result


async def test_expired_requeued_with_attempt_incremented():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1)
    job = await _claim()
    await _expire(job.id)
    assert await _reap() == ReapResult(requeued=1, dead=0)
    row = await job_row(job.id)
    assert row.status == JobStatus.pending
    assert row.infra_attempts == 1
    assert row.worker_id is None and row.lease_expires_at is None
    assert (await _claim("w2")).id == job.id  # claimable again


async def test_dead_at_cap():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1)
    for attempt in (1, 2):
        job = await _claim()
        await _expire(job.id)
        assert await _reap(3) == ReapResult(requeued=1, dead=0), attempt
    job = await _claim()
    await _expire(job.id)
    assert await _reap(3) == ReapResult(requeued=0, dead=1)
    row = await job_row(job.id)
    assert row.status == JobStatus.dead
    assert row.infra_attempts == 3
    assert row.finished_at is not None
    assert await _claim() is None  # dead jobs are never handed out again


async def test_unexpired_untouched():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1)
    job = await _claim(lease=60)
    assert await _reap() == ReapResult(requeued=0, dead=0)
    assert (await job_row(job.id)).status == JobStatus.running


async def test_only_running_jobs_are_reaped():
    seed = await seed_crawl()
    (done_id,) = await add_jobs(seed, "a.test", 1, status=JobStatus.done)
    async with async_session() as s:
        await s.execute(
            text("UPDATE jobs SET lease_expires_at = now() - interval '1 hour' WHERE id=:i"),
            {"i": done_id},
        )
        await s.commit()
    assert await _reap() == ReapResult(requeued=0, dead=0)
    assert (await job_row(done_id)).status == JobStatus.done


async def test_two_concurrent_reapers_requeue_once():
    seed = await seed_crawl()
    ids = await add_jobs(seed, "a.test", 20)
    async with async_session() as s:
        await s.execute(
            text("UPDATE jobs SET status='running', worker_id='gone', "
                 "lease_expires_at = now() - interval '1 second' WHERE crawl_id = :c"),
            {"c": seed.crawl_id},
        )
        await s.commit()
    results = await asyncio.gather(*[_reap() for _ in range(2)])
    assert sum(r.requeued for r in results) == 20
    assert [(await job_row(i)).infra_attempts for i in ids] == [1] * 20
