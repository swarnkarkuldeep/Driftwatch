import pytest
from sqlalchemy import text

from driftwatch.db import async_session
from driftwatch.models import JobKind, JobStatus
from driftwatch.queue.claim import claim_job
from driftwatch.queue.lease import NewJob, complete_job, heartbeat, release_job, reschedule_job

from .helpers import add_jobs, count_jobs, job_row, seed_crawl


async def _claim(worker: str, lease: int = 60):
    async with async_session() as s:
        return await claim_job(s, worker_id=worker, lease_seconds=lease)


async def _sql(sql: str, **params):
    async with async_session() as s:
        await s.execute(text(sql), params)
        await s.commit()


def _child(path: str, host: str = "a.test") -> NewJob:
    url = f"http://{host}/{path}"
    return NewJob(url=url, normalized_url=url, kind=JobKind.page, depth=2,
                  path_key=f"{host}/{path}", domain_host=host)


async def _complete(job_id, worker, **kw):
    async with async_session() as s:
        ok = await complete_job(s, job_id, worker, **kw)
        await s.commit()
        return ok


async def test_heartbeat_extends_lease():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1)
    job = await _claim("w1", lease=10)
    before = (await job_row(job.id)).lease_expires_at
    async with async_session() as s:
        assert await heartbeat(s, job.id, "w1", lease_seconds=100) is True
        await s.commit()
    after = (await job_row(job.id)).lease_expires_at
    assert (after - before).total_seconds() > 80


async def test_heartbeat_false_after_lease_lost():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1)
    job = await _claim("w1")
    await _sql("UPDATE jobs SET status='pending', worker_id=NULL WHERE id=:i", i=job.id)
    async with async_session() as s:
        assert await heartbeat(s, job.id, "w1", lease_seconds=60) is False


async def test_zombie_cannot_complete_requeued_job():
    """Worker A stalls, its lease is lost, the job is requeued and B takes it. When A wakes up
    and tries to complete, it must be refused; B's completion must still work."""
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1)
    job = await _claim("A")
    await _sql(
        "UPDATE jobs SET status='pending', worker_id=NULL, lease_expires_at=NULL, "
        "infra_attempts = infra_attempts + 1 WHERE id=:i", i=job.id)
    again = await _claim("B")
    assert again.id == job.id

    assert await _complete(job.id, "A", status=JobStatus.done, discovered=[_child("from-zombie")]) is False
    assert await count_jobs(seed.crawl_id) == 1, "a refused completion must not enqueue children"
    assert (await job_row(job.id)).status == JobStatus.running

    assert await _complete(job.id, "B", status=JobStatus.done) is True
    assert (await job_row(job.id)).status == JobStatus.done


async def test_complete_sets_terminal_state():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1)
    job = await _claim("w1")
    assert await _complete(job.id, "w1", status=JobStatus.failed) is True
    row = await job_row(job.id)
    assert row.status == JobStatus.failed
    assert row.finished_at is not None and row.lease_expires_at is None


async def test_complete_is_atomic_with_children():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1)
    job = await _claim("w1")

    class Boom(Exception):
        pass

    with pytest.raises(Boom):
        async with async_session() as s:
            await complete_job(s, job.id, "w1", status=JobStatus.done, discovered=[_child("c1")])
            raise Boom  # crash between the statements and the commit

    assert (await job_row(job.id)).status == JobStatus.running  # not done...
    assert await count_jobs(seed.crawl_id) == 1  # ...and no children either


async def test_children_deduped_on_complete():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1, prefix="root")
    job = await _claim("w1")
    kids = [_child("x"), _child("x"), _child("y"), _child("root0")]  # dup, dup, new, already exists
    assert await _complete(job.id, "w1", status=JobStatus.done, discovered=kids) is True
    assert await count_jobs(seed.crawl_id) == 3  # root0, x, y


async def test_children_get_their_own_domain_row():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1)
    job = await _claim("w1")
    await _complete(job.id, "w1", status=JobStatus.done, discovered=[_child("ext", host="other.test")])
    async with async_session() as s:
        n = (await s.execute(text("SELECT count(*) FROM domains WHERE host='other.test'"))).scalar_one()
    assert n == 1


async def test_reschedule_returns_job_to_pending_after_delay():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1)
    job = await _claim("w1")
    async with async_session() as s:
        assert await reschedule_job(s, job.id, "w1", delay_seconds=30) is True
        await s.commit()
    row = await job_row(job.id)
    assert row.status == JobStatus.pending
    assert row.site_attempts == 1
    assert row.worker_id is None and row.lease_expires_at is None
    assert await _claim("w2") is None  # not available for another 30s


async def test_reschedule_refused_for_non_owner():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1)
    job = await _claim("w1")
    async with async_session() as s:
        assert await reschedule_job(s, job.id, "intruder", delay_seconds=1) is False


async def test_release_returns_job_to_pending_without_counting_an_attempt():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1)
    job = await _claim("w1")
    async with async_session() as s:
        assert await release_job(s, job.id, "w1") is True
        await s.commit()
    row = await job_row(job.id)
    assert row.status == JobStatus.pending
    assert (row.site_attempts, row.infra_attempts) == (0, 0)
    assert row.worker_id is None and row.lease_expires_at is None
    assert (await _claim("w2")).id == job.id  # claimable again at once


async def test_release_refused_for_non_owner():
    seed = await seed_crawl()
    await add_jobs(seed, "a.test", 1)
    job = await _claim("w1")
    async with async_session() as s:
        assert await release_job(s, job.id, "intruder") is False
