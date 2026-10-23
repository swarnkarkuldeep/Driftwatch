"""Shared helpers for queue tests. Everything here COMMITS, because the concurrency
tests need data that other sessions (other 'workers') can see."""

from dataclasses import dataclass

from sqlalchemy import select, text

from driftwatch.db import async_session
from driftwatch.models import Crawl, CrawlStatus, Domain, Job, JobKind, JobStatus, Site


@dataclass
class Seed:
    crawl_id: int
    site_id: int
    domain_ids: dict[str, int]


async def seed_crawl(hosts: list[str] | str = "a.test", *, delay: float = 0.0) -> Seed:
    """A site, a running crawl and one Domain row per host. delay=0 disables rate limiting."""
    hosts = [hosts] if isinstance(hosts, str) else hosts
    async with async_session() as s:
        site = Site(url=f"http://{hosts[0]}", name=hosts[0], interval_seconds=21600)
        s.add(site)
        await s.flush()
        crawl = Crawl(site_id=site.id, status=CrawlStatus.running)
        s.add(crawl)
        domains = {h: Domain(host=h, delay_seconds=delay) for h in hosts}
        s.add_all(domains.values())
        await s.flush()
        seed = Seed(crawl.id, site.id, {h: d.id for h, d in domains.items()})
        await s.commit()
    return seed


async def add_jobs(
    seed: Seed,
    host: str,
    count: int,
    *,
    status: JobStatus = JobStatus.pending,
    prefix: str = "p",
) -> list[int]:
    async with async_session() as s:
        jobs = [
            Job(
                crawl_id=seed.crawl_id,
                domain_id=seed.domain_ids[host],
                url=f"http://{host}/{prefix}{i}",
                normalized_url=f"http://{host}/{prefix}{i}",
                path_key=f"{host}/{prefix}{i}",
                kind=JobKind.page,
                depth=1,
                status=status,
            )
            for i in range(count)
        ]
        s.add_all(jobs)
        await s.flush()
        ids = [j.id for j in jobs]
        await s.commit()
    return ids


async def job_row(job_id: int) -> Job:
    async with async_session() as s:
        return (await s.execute(select(Job).where(Job.id == job_id))).scalar_one()


async def count_jobs(crawl_id: int, status: JobStatus | None = None) -> int:
    async with async_session() as s:
        q = "SELECT count(*) FROM jobs WHERE crawl_id = :c"
        params = {"c": crawl_id}
        if status is not None:
            q += " AND status = :st"
            params["st"] = status.value
        return (await s.execute(text(q), params)).scalar_one()
