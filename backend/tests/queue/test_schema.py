import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from driftwatch.models import Crawl, CrawlStatus, Domain, Job, JobKind, JobStatus, Site

from ..conftest import migrate


async def make_site(session, url="http://a.test") -> Site:
    site = Site(url=url, name=url, interval_seconds=21600)
    session.add(site)
    await session.flush()
    return site


async def make_job(session, crawl, domain, normalized_url) -> Job:
    job = Job(
        crawl_id=crawl.id,
        domain_id=domain.id,
        url=normalized_url,
        normalized_url=normalized_url,
        path_key="a.test/",
        kind=JobKind.page,
        depth=0,
    )
    session.add(job)
    await session.flush()
    return job


async def test_duplicate_normalized_url_rejected(session):
    site = await make_site(session)
    crawl = Crawl(site_id=site.id, status=CrawlStatus.running)
    domain = Domain(host="a.test")
    session.add_all([crawl, domain])
    await session.flush()
    await make_job(session, crawl, domain, "http://a.test/x")
    with pytest.raises(IntegrityError):
        await make_job(session, crawl, domain, "http://a.test/x")


async def test_same_url_allowed_in_a_different_crawl(session):
    site = await make_site(session)
    c1 = Crawl(site_id=site.id, status=CrawlStatus.finished)
    c2 = Crawl(site_id=site.id, status=CrawlStatus.running)
    domain = Domain(host="a.test")
    session.add_all([c1, c2, domain])
    await session.flush()
    await make_job(session, c1, domain, "http://a.test/x")
    await make_job(session, c2, domain, "http://a.test/x")


async def test_one_running_crawl_per_site(session):
    site = await make_site(session)
    session.add(Crawl(site_id=site.id, status=CrawlStatus.running))
    await session.flush()
    session.add(Crawl(site_id=site.id, status=CrawlStatus.running))
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_many_finished_crawls_per_site_allowed(session):
    site = await make_site(session)
    session.add_all([Crawl(site_id=site.id, status=CrawlStatus.finished) for _ in range(3)])
    await session.flush()


async def test_job_defaults(session):
    site = await make_site(session)
    crawl = Crawl(site_id=site.id, status=CrawlStatus.running)
    domain = Domain(host="a.test")
    session.add_all([crawl, domain])
    await session.flush()
    job = await make_job(session, crawl, domain, "http://a.test/")
    await session.refresh(job)
    assert job.status == JobStatus.pending
    assert job.infra_attempts == 0
    assert job.site_attempts == 0
    assert job.lease_expires_at is None


async def test_migration_upgrade_downgrade(scratch_db_url):
    from sqlalchemy.ext.asyncio import create_async_engine

    await migrate(scratch_db_url, "upgrade", "head")
    engine = create_async_engine(scratch_db_url)
    query = text("SELECT tablename FROM pg_tables WHERE schemaname='public'")
    async with engine.connect() as conn:
        tables = {r[0] for r in await conn.execute(query)}
    assert {"sites", "crawls", "domains", "jobs"} <= tables

    await migrate(scratch_db_url, "downgrade", "base")
    async with engine.connect() as conn:
        tables = {r[0] for r in await conn.execute(query)}
    await engine.dispose()
    assert tables <= {"alembic_version"}
