"""The worker, end to end against the fixture site (D14-D16).

Each test runs real worker loops on the test database against a real HTTP
server, then checks two independent records: the jobs and page results in
Postgres, and the requests the fixture server says it received (`/__stats`).
"""

import asyncio
import time
from collections import Counter

import httpx
import pytest
from sqlalchemy import text

from driftwatch.config import Settings
from driftwatch.crawl.worker import crawl_until_finished, execute_job, start_crawl, worker_context
from driftwatch.db import async_session
from driftwatch.queue.claim import claim_job
from fixture_site.app import create_app
from tests.conftest import serve_in_thread

pytestmark = pytest.mark.usefixtures("clean_db")


def fast(**overrides) -> Settings:
    """No politeness delay and short retry back-off, so tests run in seconds."""
    return Settings(**{"default_domain_delay": 0.0, "retry_backoff_base_seconds": 0.05, **overrides})


async def crawl(url: str, settings: Settings | None = None, workers: int = 4) -> int:
    return await crawl_until_finished(url, settings or fast(), workers=workers, timeout=60)


async def query(sql: str, **params) -> list:
    async with async_session() as s:
        return list((await s.execute(text(sql), params)).all())


async def arrivals(base: str) -> list[dict]:
    async with httpx.AsyncClient() as c:
        stats = (await c.get(f"{base}/__stats")).json()["requests"]
    return stats.get(httpx.URL(base).netloc.decode(), [])


async def crawl_status(crawl_id: int) -> str:
    return (await query("SELECT status FROM crawls WHERE id = :id", id=crawl_id))[0].status


async def test_crawl_of_fixture_visits_each_page_once(fixture_server):
    crawl_id = await crawl(f"{fixture_server}/")
    assert await crawl_status(crawl_id) == "finished"

    requests = Counter((a["method"], a["path"], a["query"]) for a in await arrivals(fixture_server))
    repeated = {
        ("GET", "/flaky", ""): 3,  # 2 in-job retries
        ("GET", "/ratelimited", ""): 2,  # 1 polite re-queue
        # /ok's own job, plus the last hop of the two redirect chains that end there:
        # a chain's target is only known by following it.
        ("GET", "/ok", ""): 3,
    }
    for key, n in requests.items():
        assert n == repeated.get(key, 1), key
    # Three spellings of /dup, one fetch.
    assert sum(n for (_, path, _), n in requests.items() if path == "/dup") == 1
    assert not any(path.startswith("/private/") for (_, path, _) in requests)  # robots.txt obeyed

    jobs = await query("SELECT status, count(*) AS n FROM jobs WHERE crawl_id = :c GROUP BY status", c=crawl_id)
    assert {r.status for r in jobs} <= {"done", "failed", "skipped"}
    total_jobs = sum(r.n for r in jobs)
    results = await query("SELECT count(*) AS n, count(DISTINCT job_id) AS d FROM page_results WHERE crawl_id = :c", c=crawl_id)
    assert results[0].n == results[0].d == total_jobs  # exactly one result per job


async def test_robots_disallow_all_skips_and_finishes():
    with serve_in_thread(create_app(disallow_all=True)) as base:
        crawl_id = await crawl(f"{base}/")
        paths = [a["path"] for a in await arrivals(base)]
    assert await crawl_status(crawl_id) == "finished"
    assert [r.status for r in await query("SELECT status FROM jobs WHERE crawl_id = :c", c=crawl_id)] == ["skipped"]
    (result,) = await query("SELECT outcome, error FROM page_results WHERE crawl_id = :c", c=crawl_id)
    assert (result.outcome, result.error) == ("skipped", "robots")
    assert paths == ["/robots.txt"]  # the page itself was never requested


async def test_seed_redirect_to_other_host_is_internal(fixture_server, external_server):
    crawl_id = await crawl(f"{fixture_server}/moved", fast(max_pages=10))
    ext = httpx.URL(external_server).netloc.decode()
    (row,) = await query("SELECT internal_netlocs FROM crawls WHERE id = :c", c=crawl_id)
    assert ext in row.internal_netlocs
    pages = {r.url for r in await query("SELECT url FROM jobs WHERE crawl_id = :c AND kind = 'page'", c=crawl_id)}
    assert f"{external_server}/about" in pages  # the moved site's own links are crawled as internal pages
    (home,) = await query(
        "SELECT title FROM page_results WHERE crawl_id = :c AND url = :u", c=crawl_id, u=f"{external_server}/"
    )
    assert home.title == "Fixture home"  # the redirect target got its own result, with its content


async def test_seed_404_finishes_with_failed_job(fixture_server):
    crawl_id = await crawl(f"{fixture_server}/missing-page")
    assert await crawl_status(crawl_id) == "finished"
    (job,) = await query("SELECT status FROM jobs WHERE crawl_id = :c", c=crawl_id)
    (result,) = await query("SELECT outcome, status_code FROM page_results WHERE crawl_id = :c", c=crawl_id)
    assert (job.status, result.outcome, result.status_code) == ("failed", "broken", 404)


async def test_flaky_page_marked_intermittent(fixture_server):
    crawl_id = await crawl(f"{fixture_server}/flaky")
    (result,) = await query("SELECT outcome, status_code FROM page_results WHERE crawl_id = :c", c=crawl_id)
    assert (result.outcome, result.status_code) == ("intermittent", 200)
    assert [a["path"] for a in await arrivals(fixture_server)].count("/flaky") == 3


async def test_429_backs_off_domain_then_succeeds(fixture_server):
    crawl_id = await crawl(f"{fixture_server}/ratelimited")
    (job,) = await query("SELECT status, site_attempts FROM jobs WHERE crawl_id = :c", c=crawl_id)
    (result,) = await query("SELECT outcome FROM page_results WHERE crawl_id = :c", c=crawl_id)
    assert (job.status, job.site_attempts, result.outcome) == ("done", 1, "ok")  # ok, not intermittent
    times = [a["t"] for a in await arrivals(fixture_server) if a["path"] == "/ratelimited"]
    assert len(times) == 2
    assert times[1] - times[0] >= 0.95  # back-off: at least 1 s even from a zero delay


async def test_external_links_checked_once_head_then_get(fixture_server, external_server):
    crawl_id = await crawl(f"{fixture_server}/broken-links", fast(max_depth=1))
    external = Counter((a["method"], a["path"]) for a in await arrivals(external_server))
    assert external == Counter(
        {("HEAD", "/ok"): 1, ("HEAD", "/missing-page"): 1, ("GET", "/missing-page"): 1}
    )  # HEAD first; GET only when HEAD failed; never robots.txt, never parsed
    results = {
        r.url: (r.kind, r.outcome, r.status_code, r.title)
        for r in await query(
            "SELECT url, kind, outcome, status_code, title FROM page_results WHERE crawl_id = :c AND kind = 'external'",
            c=crawl_id,
        )
    }
    assert results == {
        f"{external_server}/ok": ("external", "ok", 200, None),
        f"{external_server}/missing-page": ("external", "broken", 404, None),
    }


async def test_lost_lease_cancels_fetch(fixture_server):
    settings = Settings(
        default_domain_delay=0.0, fetch_timeout_seconds=2, max_site_retries=0, lease_seconds=4, heartbeat_seconds=0.3
    )
    async with async_session() as s:
        crawl_id = await start_crawl(s, f"{fixture_server}/slow?ms=1800", settings)
        # Pretend robots.txt is already cached, so the first claim goes straight to the slow fetch.
        await s.execute(text("UPDATE domains SET robots_txt = '', robots_fetched_at = clock_timestamp()"))
        await s.commit()
    async with async_session() as s:
        job = await claim_job(s, worker_id="victim", lease_seconds=settings.lease_seconds)

    async def steal() -> None:
        await asyncio.sleep(0.5)  # the reaper and another worker, compressed into one UPDATE
        async with async_session() as s:
            await s.execute(text("UPDATE jobs SET worker_id = 'thief' WHERE id = :id"), {"id": job.id})
            await s.commit()

    started = time.monotonic()
    async with worker_context(settings) as ctx:
        await asyncio.gather(execute_job(ctx, job, "victim"), steal())
    assert time.monotonic() - started < 1.5  # cancelled at the next heartbeat, not after the 1.8 s fetch
    assert await query("SELECT id FROM page_results WHERE crawl_id = :c", c=crawl_id) == []
    (row,) = await query("SELECT status, worker_id FROM jobs WHERE id = :id", id=job.id)
    assert (row.status, row.worker_id) == ("running", "thief")  # untouched: it belongs to the thief now


async def test_calendar_trap_bounded(fixture_server):
    crawl_id = await crawl(f"{fixture_server}/calendar/2026/01")
    assert await crawl_status(crawl_id) == "finished"
    (row,) = await query("SELECT count(*) AS n, max(depth) AS d FROM jobs WHERE crawl_id = :c", c=crawl_id)
    assert (row.n, row.d) == (21, 10)  # the seed plus 10 months each way, then max_depth stops it


async def test_start_crawl_returns_the_running_crawl(fixture_server):
    async with async_session() as s:
        first = await start_crawl(s, f"{fixture_server}/", fast())
        second = await start_crawl(s, f"{fixture_server}/", fast())
        await s.commit()
    assert first == second  # "crawl now" while one is running returns it (spec 10a item 5)


async def test_canonical_target_is_fetched(fixture_server):
    # Nothing links to /seo/canonical-gone; the page declares it as its canonical
    # URL. The crawl must fetch it to know whether the canonical is broken (D17).
    crawl_id = await crawl(f"{fixture_server}/seo/broken-canonical", fast(max_depth=1))
    rows = await query("SELECT url, status FROM jobs WHERE crawl_id = :c ORDER BY url", c=crawl_id)
    assert [(r.url, r.status) for r in rows] == [
        (f"{fixture_server}/seo/broken-canonical", "done"),
        (f"{fixture_server}/seo/canonical-gone", "failed"),
    ]


async def test_https_site_gets_one_certificate_check(tmp_path):
    # Self-signed, expiring in 5 days: the fetch fails verification (an ssl
    # broken link, on the seed itself), yet the expiry date is still read (D20).
    import datetime as dt

    from fixture_site.app import create_app
    from tests.conftest import serve_in_thread
    from tests.tls import make_cert

    certfile, keyfile = make_cert(tmp_path, not_after=dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=5, hours=1))
    with serve_in_thread(create_app(), certfile=certfile, keyfile=keyfile) as base:
        crawl_id = await crawl(f"{base}/ok")
    rows = await query("SELECT page_url, type, detail FROM findings WHERE crawl_id = :c ORDER BY type", c=crawl_id)
    assert [(r.type, r.detail.get("status"), r.detail.get("days_left")) for r in rows] == [
        ("broken_link", "ssl", None), ("ssl_expiring", None, 5)]
    assert len(await query("SELECT 1 FROM ssl_checks WHERE crawl_id = :c", c=crawl_id)) == 1


async def test_content_change_between_two_crawls(fixture_server):
    # The phase's stop-and-review scenario: only /changing changed; /noise differs
    # on every request only by noise, so it must not show up (D19).
    first = await crawl(f"{fixture_server}/", fast(max_depth=1))
    async with httpx.AsyncClient() as c:
        await c.post(f"{fixture_server}/__mutate", params={"fix": "changing"})
    second = await crawl(f"{fixture_server}/", fast(max_depth=1))
    assert first != second
    changes = await query("SELECT url, diff FROM content_snapshots WHERE crawl_id = :c AND diff IS NOT NULL", c=second)
    assert [r.url for r in changes] == [f"{fixture_server}/changing"]
    assert "+This is version 2 of the changing page." in changes[0].diff
    first_snapshots = await query("SELECT count(*) AS n FROM content_snapshots WHERE crawl_id = :c", c=first)
    assert first_snapshots[0].n > 10  # every parsed page got its first snapshot


async def test_second_crawl_after_a_fix_shows_one_fixed_rest_ongoing(fixture_server, external_server):
    # The phase's stop-and-review scenario (D21).
    first = await crawl(f"{fixture_server}/")
    async with httpx.AsyncClient() as c:
        await c.post(f"{fixture_server}/__reset")  # /flaky fails twice again, like a fresh visit
        await c.post(f"{fixture_server}/__mutate", params={"fix": "broken-link"})
    second = await crawl(f"{fixture_server}/")
    rows = await query("SELECT crawl_id, page_url, type, detail_key, status FROM findings WHERE crawl_id IN (:a, :b)",
                       a=first, b=second)
    first_rows = [r for r in rows if r.crawl_id == first]
    second_rows = [r for r in rows if r.crawl_id == second]
    assert {r.status for r in first_rows} == {"new"}
    fixed = [(r.page_url, r.type, r.detail_key) for r in second_rows if r.status == "fixed"]
    assert fixed == [(f"{fixture_server}/broken-links", "broken_link", f"{fixture_server}/missing-page")]
    assert sorted(r.status for r in second_rows) == ["fixed"] + ["ongoing"] * (len(first_rows) - 1)
    scores = await query("SELECT id, health_score FROM crawls WHERE id IN (:a, :b) ORDER BY id", a=first, b=second)
    assert all(r.health_score is not None for r in scores)
    assert scores[1].health_score >= scores[0].health_score  # one problem fewer
