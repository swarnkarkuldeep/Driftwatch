"""The crawl command, checked against the fixture's expected-findings manifest (D8)."""

import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text

from driftwatch.__main__ import format_report
from driftwatch.config import Settings
from driftwatch.crawl.report import crawl_report
from driftwatch.crawl.worker import crawl_until_finished
from driftwatch.db import async_session
from fixture_site.expected import manifest_for
from tests.conftest import TEST_DATABASE_URL

pytestmark = pytest.mark.usefixtures("clean_db")
BACKEND = Path(__file__).parent.parent


def path(url: str, base: str) -> str:
    return url[len(base):] if url.startswith(base) else url


async def test_crawl_matches_expected_manifest(fixture_server, external_server):
    settings = Settings(default_domain_delay=0.0, retry_backoff_base_seconds=0.05)
    crawl_id = await crawl_until_finished(f"{fixture_server}/", settings, workers=4, timeout=90)
    async with async_session() as s:
        report = await crawl_report(s, crawl_id)
    expected = manifest_for(external_server)

    assert report.finished
    assert {(path(b.referrer, fixture_server), path(b.url, fixture_server), b.status) for b in report.broken_links} == {
        (e["route"], e["link"], e["status"])
        for e in expected["broken_internal_links"] + expected["broken_external_links"]
    }
    assert {(path(r.url, fixture_server), r.hops, path(r.final_url, fixture_server)) for r in report.long_redirects} == {
        (e["start"], e["hops"], e["final"]) for e in expected["redirect_chains"]
    }
    assert {path(r.url, fixture_server) for r in report.redirect_loops} == {e["start"] for e in expected["redirect_loops"]}
    assert {path(u, fixture_server) for u in report.skipped_robots} == {e["route"] for e in expected["robots_disallowed"]}
    assert {path(u, fixture_server) for u in report.intermittent} == {e["route"] for e in expected["intermittent"]}
    assert report.dead == []

    text = format_report(report)
    assert "Broken links (3)" in text and "/missing-page" in text


def test_crawl_command_runs_as_a_program(fixture_server, test_db):
    # The real entry point, in a child process, against the test database.
    env = {**os.environ, "DATABASE_URL": TEST_DATABASE_URL}
    proc = subprocess.run(
        [sys.executable, "-m", "driftwatch", "crawl", f"{fixture_server}/broken-links", "--delay", "0",
         "--max-pages", "8"],
        cwd=BACKEND, env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Broken links" in proc.stdout
    assert f"{httpx.URL(fixture_server).netloc.decode()}/missing-page" in proc.stdout


async def test_format_findings_groups_by_type():
    from driftwatch.__main__ import format_findings
    from driftwatch.analysis.findings import record_findings
    from tests.analysis.helpers import add_result, seed_crawl

    seed = await seed_crawl()
    missing = await add_result(seed, "/missing", status_code=404, outcome="broken", parsed=False)
    page = await add_result(seed, "/a", links=[missing], title=None)
    async with async_session() as s:
        await record_findings(s, seed.crawl_id)
        await s.commit()
        out = await format_findings(s, seed.crawl_id)
    assert "broken_link (1)" in out and f"{page}\n      -> {missing}  [404]" in out
    assert "missing_title (1)" in out
    assert "Dead jobs (0)" in out


def test_findings_command_runs_as_a_program(fixture_server, test_db):
    env = {**os.environ, "DATABASE_URL": TEST_DATABASE_URL}
    run = lambda *args: subprocess.run(  # noqa: E731
        [sys.executable, "-m", "driftwatch", *args], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=120)
    crawl = run("crawl", f"{fixture_server}/broken-links", "--delay", "0", "--max-pages", "8")
    assert crawl.returncode == 0, crawl.stderr
    crawl_id = crawl.stdout.split()[1].rstrip(":")  # "Crawl 7: finished ..."
    proc = run("findings", crawl_id)
    assert proc.returncode == 0, proc.stderr
    assert "broken_link (3)" in proc.stdout and "/missing-page" in proc.stdout  # /missing-page, /gone, external


async def test_format_changes_shows_each_diff():
    from driftwatch.__main__ import format_changes
    from driftwatch.analysis.content import record_content
    from tests.analysis.helpers import next_crawl, seed_crawl

    seed = await seed_crawl()
    async with async_session() as s:
        await record_content(s, site_id=seed.site_id, crawl_id=seed.crawl_id, url="http://a.test/p", main_text="old")
        await s.commit()
    seed = await next_crawl(seed)
    async with async_session() as s:
        await record_content(s, site_id=seed.site_id, crawl_id=seed.crawl_id, url="http://a.test/p", main_text="new")
        await s.commit()
        out = await format_changes(s, seed.crawl_id)
    assert "1 page changed" in out
    assert "http://a.test/p" in out and "-old" in out and "+new" in out


async def test_ssl_command_prints_days_left(tmp_path):
    import asyncio
    import datetime as dt

    from tests.tls import tls_server

    async with tls_server(tmp_path, not_after=dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=9, hours=1)) as port:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "driftwatch", "ssl", f"127.0.0.1:{port}", cwd=BACKEND,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), 60)
    assert proc.returncode == 0, err.decode()
    assert f"127.0.0.1:{port}: 9 days left" in out.decode()


async def test_format_comparison_lists_by_status_with_health():
    from driftwatch.__main__ import format_comparison
    from driftwatch.analysis.finish import analyze_finished_crawl
    from tests.analysis.helpers import add_result, next_crawl, seed_crawl

    seed = await seed_crawl()
    await add_result(seed, "/a", title=None)
    await add_result(seed, "/b", h1_count=0)
    async with async_session() as s:
        await analyze_finished_crawl(s, seed.crawl_id)
        await s.commit()
    seed = await next_crawl(seed)
    await add_result(seed, "/a")
    await add_result(seed, "/b", h1_count=0)
    async with async_session() as s:
        await analyze_finished_crawl(s, seed.crawl_id)
        await s.execute(text("UPDATE crawls SET status = 'finished' WHERE id = :c"), {"c": seed.crawl_id})
        await s.commit()
        out = await format_comparison(s, seed.site_id)
    assert f"Crawl {seed.crawl_id}" in out and "health" in out
    assert "fixed (1)\n  missing_title  http://a.test/a" in out
    assert "ongoing (1)\n  missing_h1  http://a.test/b" in out
    assert "new (0)" in out


def test_crawl_report_names_the_site(fixture_server, test_db):
    env = {**os.environ, "DATABASE_URL": TEST_DATABASE_URL}
    proc = subprocess.run(
        [sys.executable, "-m", "driftwatch", "crawl", f"{fixture_server}/ok", "--delay", "0"],
        cwd=BACKEND, env=env, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert "(site 1)" in proc.stdout.splitlines()[0]
