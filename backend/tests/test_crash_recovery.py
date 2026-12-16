"""Crash recovery end to end (D5, D6, D14): kill a real worker process mid-crawl
and watch another one finish the crawl; poison one URL and watch it go dead."""

import pytest
from sqlalchemy import text

from driftwatch.config import Settings
from driftwatch.crawl import worker as worker_module
from driftwatch.crawl.report import crawl_report
from driftwatch.crawl.worker import crawl_until_finished
from driftwatch.db import async_session
from driftwatch.demos.crash_demo import run_crash_demo
from tests.conftest import TEST_DATABASE_URL

pytestmark = pytest.mark.usefixtures("clean_db")


async def query(sql: str, **params) -> list:
    async with async_session() as s:
        return list((await s.execute(text(sql), params)).all())


async def test_killed_worker_process_crawl_still_finishes(fixture_server):
    summary = await run_crash_demo(f"{fixture_server}/slow-links", database_url=TEST_DATABASE_URL, timeout=90)

    assert summary.killed_job_ids, "worker A was killed while holding at least one job"
    assert summary.finished
    jobs = await query("SELECT id, status, infra_attempts FROM jobs WHERE crawl_id = :c", c=summary.crawl_id)
    assert not [j for j in jobs if j.status in ("running", "pending")]
    killed = [j for j in jobs if j.id in summary.killed_job_ids]
    assert all(j.infra_attempts >= 1 for j in killed)  # requeued by the reaper after A's lease ran out
    assert all(j.status != "dead" for j in jobs)  # one crash is far from the dead-letter cap
    results = await query(
        "SELECT count(*) AS n, count(DISTINCT job_id) AS d FROM page_results WHERE crawl_id = :c", c=summary.crawl_id
    )
    assert results[0].n == results[0].d == len(jobs)  # every URL exactly once: the zombie wrote nothing


async def test_poison_url_goes_dead(fixture_server, monkeypatch):
    poison = f"{fixture_server}/ok"
    real_fetch = worker_module.fetch

    async def fetch_that_crashes_on_poison(client, url, **kwargs):
        if url == poison:
            raise RuntimeError("simulated crash while processing the poison URL")
        return await real_fetch(client, url, **kwargs)

    monkeypatch.setattr(worker_module, "fetch", fetch_that_crashes_on_poison)
    settings = Settings(
        default_domain_delay=0.0, fetch_timeout_seconds=1, max_site_retries=0, lease_seconds=2, heartbeat_seconds=0.5
    )
    crawl_id = await crawl_until_finished(
        f"{fixture_server}/broken-links", settings.model_copy(update={"max_depth": 1}), workers=2, timeout=60
    )

    (row,) = await query("SELECT status, infra_attempts FROM jobs WHERE crawl_id = :c AND url = :u", c=crawl_id, u=poison)
    assert (row.status, row.infra_attempts) == ("dead", 3)
    async with async_session() as s:
        report = await crawl_report(s, crawl_id)
    assert report.finished
    assert report.dead == [poison]
    assert poison not in {b.url for b in report.broken_links}  # a crashing URL is not a broken link (D6)
