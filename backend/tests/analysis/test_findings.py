"""Fetch-outcome findings, persistence and identity (Task 6.2, D17)."""

import pytest
from sqlalchemy import text

from driftwatch.analysis.findings import dead_jobs, record_findings
from driftwatch.config import Settings
from driftwatch.crawl.worker import crawl_until_finished
from driftwatch.db import async_session
from driftwatch.models import JobKind, JobStatus
from fixture_site.expected import manifest_for
from tests.analysis.helpers import add_result, seed_crawl

pytestmark = pytest.mark.usefixtures("clean_db")


async def record(crawl_id: int) -> int:
    async with async_session() as s:
        n = await record_findings(s, crawl_id)
        await s.commit()
    return n


async def findings(crawl_id: int, type_: str | None = None) -> list:
    sql = "SELECT page_url, type, detail_key, detail FROM findings WHERE crawl_id = :c"
    if type_:
        sql += " AND type = :t"
    async with async_session() as s:
        return list((await s.execute(text(sql + " ORDER BY page_url, type, detail_key"), {"c": crawl_id, "t": type_})).all())


async def test_broken_link_reported_on_each_linking_page():
    seed = await seed_crawl()
    missing = await add_result(seed, "/missing", status_code=404, outcome="broken", parsed=False)
    a = await add_result(seed, "/a", links=[missing])
    b = await add_result(seed, "/b", links=[missing, "http://a.test/a"])
    await record(seed.crawl_id)
    rows = await findings(seed.crawl_id, "broken_link")
    assert [(r.page_url, r.detail_key, r.detail) for r in rows] == [
        (a, missing, {"status": 404, "external": False}),
        (b, missing, {"status": 404, "external": False}),
    ]


async def test_broken_external_link_finding():
    seed = await seed_crawl()
    ext = await add_result(seed, "http://other.test/x", kind=JobKind.external, status_code=404, outcome="broken",
                           parsed=False)
    page = await add_result(seed, "/a", links=[ext])
    await record(seed.crawl_id)
    rows = await findings(seed.crawl_id, "broken_link")
    assert [(r.page_url, r.detail_key, r.detail["external"]) for r in rows] == [(page, ext, True)]


async def test_unreachable_link_reports_the_error():
    seed = await seed_crawl()
    dns = await add_result(seed, "/dns", status_code=None, outcome="broken", parsed=False, error="dns")
    page = await add_result(seed, "/a", links=[dns])
    await record(seed.crawl_id)
    assert [(r.page_url, r.detail["status"]) for r in await findings(seed.crawl_id, "broken_link")] == [(page, "dns")]


async def test_timeout_is_its_own_type():
    seed = await seed_crawl()
    slow = await add_result(seed, "/slow", status_code=None, outcome="broken", parsed=False, error="timeout")
    page = await add_result(seed, "/a", links=[slow])
    await record(seed.crawl_id)
    assert [(r.page_url, r.type, r.detail_key) for r in await findings(seed.crawl_id)] == [(page, "timeout", slow)]


async def test_broken_seed_is_reported_on_itself():
    seed = await seed_crawl()
    home = await add_result(seed, "/", status_code=404, outcome="broken", parsed=False, depth=0)
    await record(seed.crawl_id)
    assert [(r.page_url, r.type, r.detail_key) for r in await findings(seed.crawl_id)] == [(home, "broken_link", home)]


async def test_broken_page_nobody_links_to_is_not_a_broken_link():
    # A canonical or redirect target: its problem is reported where it is used
    # (broken_canonical, or the redirect source's broken link), not twice.
    seed = await seed_crawl()
    await add_result(seed, "/canonical-gone", status_code=404, outcome="broken", parsed=False)
    await record(seed.crawl_id)
    assert await findings(seed.crawl_id) == []


def chain(*statuses: int) -> list[dict]:
    return [{"url": f"http://a.test/r{i}", "status": s} for i, s in enumerate(statuses)]


async def test_chain_over_two_hops_flagged_but_two_hops_not():
    seed = await seed_crawl()
    three = await add_result(seed, "/r3", chain=chain(301, 301, 301), final_url="http://a.test/ok", parsed=False)
    await add_result(seed, "/r2", chain=chain(301, 301), final_url="http://a.test/ok", parsed=False)
    await record(seed.crawl_id)
    rows = await findings(seed.crawl_id)
    assert [(r.page_url, r.type) for r in rows] == [(three, "redirect_chain_too_long")]
    assert rows[0].detail == {"hops": 3, "final_url": "http://a.test/ok", "chain": chain(301, 301, 301)}


async def test_too_many_redirects_is_a_long_chain():
    seed = await seed_crawl()
    url = await add_result(seed, "/r", chain=chain(*[302] * 5), outcome="broken", status_code=302,
                           error="too_many_redirects", parsed=False)
    await record(seed.crawl_id)
    assert [(r.page_url, r.type, r.detail["gave_up"]) for r in await findings(seed.crawl_id)] == [
        (url, "redirect_chain_too_long", True)]


async def test_loop_finding():
    seed = await seed_crawl()
    url = await add_result(seed, "/loop/a", chain=chain(302, 302), outcome="broken", status_code=302,
                           error="redirect_loop", parsed=False)
    linker = await add_result(seed, "/p", links=[url])
    await record(seed.crawl_id)
    # One finding, on the looping URL; a loop is not also a broken link.
    assert [(r.page_url, r.type) for r in await findings(seed.crawl_id)] == [(url, "redirect_loop")]
    assert linker


async def test_intermittent_is_its_own_finding_not_healthy():
    seed = await seed_crawl()
    url = await add_result(seed, "/flaky", outcome="intermittent")
    await record(seed.crawl_id)
    assert [(r.page_url, r.type) for r in await findings(seed.crawl_id)] == [(url, "intermittent")]


async def test_ok_skipped_and_rate_limited_pages_have_no_findings():
    seed = await seed_crawl()
    await add_result(seed, "/ok")
    await add_result(seed, "/private", outcome="skipped", status_code=None, parsed=False, error="robots")
    await add_result(seed, "/file.pdf", parsed=False, content_type="application/pdf")
    assert await record(seed.crawl_id) == 0


async def test_seo_findings_are_recorded_too():
    seed = await seed_crawl()
    url = await add_result(seed, "/untitled", title=None)
    await record(seed.crawl_id)
    assert [(r.page_url, r.type) for r in await findings(seed.crawl_id)] == [(url, "missing_title")]


async def test_dead_jobs_are_not_findings():
    seed = await seed_crawl()
    dead = await add_result(seed, "/poison", job_status=JobStatus.dead, outcome="ok", parsed=False)
    async with async_session() as s:
        await s.execute(text("DELETE FROM page_results WHERE url = :u"), {"u": dead})  # dead jobs have no result
        await s.commit()
    assert await record(seed.crawl_id) == 0
    async with async_session() as s:
        assert [j.url for j in await dead_jobs(s, seed.crawl_id)] == [dead]


async def test_record_is_idempotent():
    seed = await seed_crawl()
    missing = await add_result(seed, "/missing", status_code=404, outcome="broken", parsed=False)
    await add_result(seed, "/a", links=[missing], title=None)
    assert await record(seed.crawl_id) == 2
    assert await record(seed.crawl_id) == 0
    assert len(await findings(seed.crawl_id)) == 2


async def test_very_long_identity_fits_the_unique_index():
    # Titles and URLs can be long; a btree entry cannot exceed ~2.7 kB. The identity is hashed.
    seed = await seed_crawl()
    title = "é" * 3000
    await add_result(seed, "/a", title=title)
    await add_result(seed, "/b", title=title)
    assert await record(seed.crawl_id) == 2


# --- end to end ---------------------------------------------------------------


def path(url: str, base: str) -> str:
    return url[len(base):] if url.startswith(base) else url


async def test_finished_crawl_findings_match_expected_manifest(fixture_server, external_server):
    settings = Settings(default_domain_delay=0.0, retry_backoff_base_seconds=0.05)
    crawl_id = await crawl_until_finished(f"{fixture_server}/", settings, workers=4, timeout=90)
    expected = manifest_for(external_server)
    rows = await findings(crawl_id)  # recorded when the crawl finished: no explicit call
    got: dict[str, set] = {}
    for r in rows:
        got.setdefault(r.type, set()).add((path(r.page_url, fixture_server), path(r.detail_key, fixture_server)))

    assert got.pop("broken_link") == {
        (e["route"], e["link"]) for e in expected["broken_internal_links"] + expected["broken_external_links"]}
    assert got.pop("redirect_chain_too_long") == {(e["start"], "") for e in expected["redirect_chains"]}
    assert got.pop("redirect_loop") == {(e["start"], "") for e in expected["redirect_loops"]}
    assert got.pop("intermittent") == {(e["route"], "") for e in expected["intermittent"]}
    assert got.pop("duplicate_title") == {
        (r, e["title"]) for e in expected["duplicate_title_groups"] for r in e["routes"]}
    assert got.pop("duplicate_meta_description") == {
        (r, e["description"]) for e in expected["duplicate_meta_description_groups"] for r in e["routes"]}
    seo = {(e["route"], issue) for e in expected["seo"] for issue in e["issues"]}
    got_seo = {(page, type_) for type_, pairs in got.items() for page, _ in pairs}
    assert got_seo == seo  # every remaining finding is an expected single-page SEO issue, and none is missing
    canonical = next(e for e in expected["seo"] if "broken_canonical" in e["issues"])
    assert got["broken_canonical"] == {(canonical["route"], canonical["canonical"])}
