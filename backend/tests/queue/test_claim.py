import asyncio
import time

from sqlalchemy import text

from driftwatch.db import async_session
from driftwatch.models import JobStatus
from driftwatch.queue.claim import claim_job

from .helpers import add_jobs, job_row, seed_crawl


async def _claim(worker: str = "w1", lease: int = 60):
    async with async_session() as s:
        return await claim_job(s, worker_id=worker, lease_seconds=lease)


async def _domain_next_allowed(domain_id: int):
    async with async_session() as s:
        q = text("SELECT next_allowed_fetch_at FROM domains WHERE id = :d")
        return (await s.execute(q, {"d": domain_id})).scalar_one()


async def test_returns_none_when_empty():
    await seed_crawl()
    assert await _claim() is None


async def test_claim_marks_job_running_with_lease():
    seed = await seed_crawl()
    (job_id,) = await add_jobs(seed, "a.test", 1)
    claimed = await _claim("worker-7", lease=60)
    assert claimed is not None and claimed.id == job_id
    row = await job_row(job_id)
    assert row.status == JobStatus.running
    assert row.worker_id == "worker-7"
    lease_len = (row.lease_expires_at - row.claimed_at).total_seconds()
    assert 59.9 < lease_len < 60.1


async def test_shallow_jobs_are_claimed_first():
    seed = await seed_crawl()
    async with async_session() as s:
        await s.execute(
            text(
                "INSERT INTO jobs (crawl_id, domain_id, url, normalized_url, path_key, kind, depth) "
                "VALUES (:c, :d, 'http://a.test/deep', 'http://a.test/deep', 'a.test/deep', 'page', 5), "
                "       (:c, :d, 'http://a.test/top',  'http://a.test/top',  'a.test/top',  'page', 0)"
            ),
            {"c": seed.crawl_id, "d": seed.domain_ids["a.test"]},
        )
        await s.commit()
    first = await _claim()
    assert first.url == "http://a.test/top"


async def test_claim_respects_available_at():
    seed = await seed_crawl()
    (job_id,) = await add_jobs(seed, "a.test", 1)
    async with async_session() as s:
        await s.execute(
            text("UPDATE jobs SET available_at = now() + interval '1 hour' WHERE id = :i"),
            {"i": job_id},
        )
        await s.commit()
    assert await _claim() is None
    async with async_session() as s:
        await s.execute(
            text("UPDATE jobs SET available_at = now() - interval '1 second' WHERE id = :i"),
            {"i": job_id},
        )
        await s.commit()
    assert (await _claim()).id == job_id


async def test_no_double_claim_under_concurrency():
    hosts = [f"h{i}.test" for i in range(20)]
    seed = await seed_crawl(hosts, delay=0.0)
    all_ids: set[int] = set()
    for h in hosts:
        all_ids.update(await add_jobs(seed, h, 10))
    assert len(all_ids) == 200

    claimed: list[int] = []

    async def claimer(n: int):
        # A None means "nothing claimable right now" (SKIP LOCKED skips domains other
        # workers are mid-claim on), not "queue empty", so a claimer may quit early.
        while (job := await _claim(f"w{n}")) is not None:
            claimed.append(job.id)

    await asyncio.gather(*[claimer(n) for n in range(16)])
    while (job := await _claim("drain")) is not None:  # sweep up anything quit-early left behind
        claimed.append(job.id)

    assert len(claimed) == 200, "a job was claimed twice or never"
    assert set(claimed) == all_ids


async def test_domain_slot_spacing():
    seed = await seed_crawl("a.test", delay=0.2)
    ids = await add_jobs(seed, "a.test", 5)

    async def claimer(n: int):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if (job := await _claim(f"w{n}")) is not None:
                return
            await asyncio.sleep(0.01)

    await asyncio.gather(*[claimer(n) for n in range(5)])
    stamps = sorted([(await job_row(i)).claimed_at for i in ids])
    assert all(s is not None for s in stamps)
    gaps = [(b - a).total_seconds() for a, b in zip(stamps, stamps[1:])]
    assert min(gaps) >= 0.18, gaps


async def test_fairness_small_site_not_starved():
    seed = await seed_crawl(["big.test", "small.test"], delay=0.0)
    await add_jobs(seed, "big.test", 100)
    small_ids = set(await add_jobs(seed, "small.test", 2))
    first_four = [(await _claim()).id for _ in range(4)]
    assert small_ids <= set(first_four)


async def test_slot_not_spent_without_job():
    """The domain looks claimable in step 1 (it has a pending job) but another worker holds
    that job's row lock, so step 2 finds nothing. The slot reservation must be rolled back."""
    seed = await seed_crawl("a.test", delay=30.0)
    (job_id,) = await add_jobs(seed, "a.test", 1)
    domain_id = seed.domain_ids["a.test"]
    before = await _domain_next_allowed(domain_id)

    async with async_session() as holder:  # another worker mid-claim on that very job
        await holder.execute(text("SELECT id FROM jobs WHERE id = :i FOR UPDATE"), {"i": job_id})
        assert await _claim() is None
        assert await _domain_next_allowed(domain_id) == before
        await holder.rollback()

    assert (await _claim()).id == job_id  # slot was never spent, so the job is claimable now
