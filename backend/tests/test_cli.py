"""The crawl command, checked against the fixture's expected-findings manifest (D8)."""

import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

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
