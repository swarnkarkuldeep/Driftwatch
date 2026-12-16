"""Crawl-over-crawl comparison (Task 8.1, D21): new, ongoing, fixed, unverified."""

import pytest
from sqlalchemy import text

from driftwatch.analysis.compare import FindingStatus, compare_crawl
from driftwatch.analysis.findings import record_findings
from driftwatch.db import async_session
from tests.analysis.helpers import add_result, next_crawl, seed_crawl

pytestmark = pytest.mark.usefixtures("clean_db")
NEW, ONGOING, FIXED, UNVERIFIED = (FindingStatus.new, FindingStatus.ongoing, FindingStatus.fixed,
                                   FindingStatus.unverified)


async def finish(seed) -> dict:
    """What finalization does: record the findings, then compare with the previous crawl."""
    async with async_session() as s:
        await record_findings(s, seed.crawl_id)
        result = await compare_crawl(s, seed.site_id, seed.crawl_id)
        await s.commit()
    return {status: sorted((f.page_url.removeprefix("http://a.test"), f.type) for f in found)
            for status, found in result.items() if found}


async def test_first_crawl_all_new():
    seed = await seed_crawl()
    await add_result(seed, "/a", title=None)
    await add_result(seed, "/b", h1_count=0)
    assert await finish(seed) == {NEW: [("/a", "missing_title"), ("/b", "missing_h1")]}


async def test_same_site_twice_all_ongoing():
    seed = await seed_crawl()
    await add_result(seed, "/a", title=None)
    await finish(seed)
    seed = await next_crawl(seed)
    await add_result(seed, "/a", title=None)
    assert await finish(seed) == {ONGOING: [("/a", "missing_title")]}


async def test_new_finding_detected():
    seed = await seed_crawl()
    await add_result(seed, "/a", title=None)
    await finish(seed)
    seed = await next_crawl(seed)
    await add_result(seed, "/a", title=None, h1_count=0)
    assert await finish(seed) == {NEW: [("/a", "missing_h1")], ONGOING: [("/a", "missing_title")]}


async def test_fixed_requires_refetch_and_clean():
    seed = await seed_crawl()
    await add_result(seed, "/a", title=None)
    await finish(seed)
    seed = await next_crawl(seed)
    await add_result(seed, "/a")  # re-fetched, has a title now
    assert await finish(seed) == {FIXED: [("/a", "missing_title")]}


async def test_unreached_page_findings_unverified_and_carried():
    seed = await seed_crawl()
    await add_result(seed, "/a", title=None)
    await finish(seed)
    seed = await next_crawl(seed)
    await add_result(seed, "/other")  # capped before reaching /a: nothing known about it
    assert await finish(seed) == {UNVERIFIED: [("/a", "missing_title")]}
    seed = await next_crawl(seed)  # the crawl after compares against the carried finding
    await add_result(seed, "/a")
    assert await finish(seed) == {FIXED: [("/a", "missing_title")]}


async def test_fixed_findings_are_not_carried_further():
    seed = await seed_crawl()
    await add_result(seed, "/a", title=None)
    await finish(seed)
    seed = await next_crawl(seed)
    await add_result(seed, "/a")
    await finish(seed)
    seed = await next_crawl(seed)
    await add_result(seed, "/a")
    assert await finish(seed) == {}


async def test_error_page_does_not_verify_content_findings():
    seed = await seed_crawl()
    await add_result(seed, "/a", title=None)
    await finish(seed)
    seed = await next_crawl(seed)
    await add_result(seed, "/a", status_code=500, outcome="broken", parsed=False)
    assert (await finish(seed))[UNVERIFIED] == [("/a", "missing_title")]


async def test_broken_link_unverified_when_target_not_refetched():
    seed = await seed_crawl()
    missing = await add_result(seed, "/missing", status_code=404, outcome="broken", parsed=False)
    await add_result(seed, "/a", links=[missing])
    await finish(seed)
    seed = await next_crawl(seed)
    await add_result(seed, "/a", links=[missing])  # still links to it; the crawl stopped before fetching it
    assert await finish(seed) == {UNVERIFIED: [("/a", "broken_link")]}


async def test_broken_link_fixed_when_the_link_is_removed():
    seed = await seed_crawl()
    missing = await add_result(seed, "/missing", status_code=404, outcome="broken", parsed=False)
    await add_result(seed, "/a", links=[missing])
    await finish(seed)
    seed = await next_crawl(seed)
    await add_result(seed, "/a", links=[])
    assert await finish(seed) == {FIXED: [("/a", "broken_link")]}


async def test_broken_link_fixed_when_the_target_works_again():
    seed = await seed_crawl()
    missing = await add_result(seed, "/missing", status_code=404, outcome="broken", parsed=False)
    await add_result(seed, "/a", links=[missing])
    await finish(seed)
    seed = await next_crawl(seed)
    await add_result(seed, "/missing")
    await add_result(seed, "/a", links=[missing])
    assert await finish(seed) == {FIXED: [("/a", "broken_link")]}


async def test_duplicate_unverified_when_the_other_page_was_not_reached():
    seed = await seed_crawl()
    await add_result(seed, "/a", title="Same")
    await add_result(seed, "/b", title="Same")
    await finish(seed)
    seed = await next_crawl(seed)
    await add_result(seed, "/a", title="Same")
    assert await finish(seed) == {UNVERIFIED: [("/a", "duplicate_title"), ("/b", "duplicate_title")]}


async def test_duplicate_fixed_when_the_title_changed():
    seed = await seed_crawl()
    await add_result(seed, "/a", title="Same")
    await add_result(seed, "/b", title="Same")
    await finish(seed)
    seed = await next_crawl(seed)
    await add_result(seed, "/a", title="Different now")
    assert await finish(seed) == {FIXED: [("/a", "duplicate_title")],
                                  UNVERIFIED: [("/b", "duplicate_title")]}


async def test_intermittent_to_clean_is_fixed_of_intermittent_finding():
    seed = await seed_crawl()
    await add_result(seed, "/flaky", outcome="intermittent")
    await finish(seed)
    seed = await next_crawl(seed)
    await add_result(seed, "/flaky")
    assert await finish(seed) == {FIXED: [("/flaky", "intermittent")]}


async def test_ssl_unverified_when_the_host_was_not_checked():
    seed = await seed_crawl()
    async with async_session() as s:
        await s.execute(text("INSERT INTO ssl_checks (crawl_id, host, not_after, checked_at) "
                             "VALUES (:c, 'a.test', now() + interval '3 days', now())"), {"c": seed.crawl_id})
        await s.commit()
    await add_result(seed, "/a")
    await finish(seed)
    seed = await next_crawl(seed)
    await add_result(seed, "/a")
    result = await finish(seed)
    assert result == {UNVERIFIED: [("https://a.test/", "ssl_expiring")]}


async def test_compare_is_idempotent():
    seed = await seed_crawl()
    await add_result(seed, "/a", title=None)
    await add_result(seed, "/b", h1_count=0)
    await finish(seed)
    seed = await next_crawl(seed)
    await add_result(seed, "/a")
    first = await finish(seed)
    assert await finish(seed) == first == {FIXED: [("/a", "missing_title")], UNVERIFIED: [("/b", "missing_h1")]}


async def test_previous_crawl_is_of_the_same_site():
    seed = await seed_crawl()
    await add_result(seed, "/a", title=None)
    await finish(seed)
    other = await seed_crawl("b.test")
    other.domain_ids["a.test"] = seed.domain_ids["a.test"]
    await add_result(other, "/a")
    assert await finish(other) == {}
