"""SEO checks (Task 6.1). Single-page checks run on the real fixture pages,
parsed exactly as the worker parses them; cross-page checks on hand-made rows."""

import httpx
import pytest

from driftwatch.analysis.seo import FindingDraft, crawl_seo_findings, page_seo_findings
from driftwatch.crawl.parser import ParsedPage, parse_page
from driftwatch.db import async_session
from fixture_site.expected import EXPECTED
from tests.analysis.helpers import Seed, add_result, seed_crawl

CRAWL_LEVEL = {"broken_canonical"}  # needs other pages' results, so not a single-page check


async def parsed(base: str, path: str) -> ParsedPage:
    async with httpx.AsyncClient() as c:
        r = await c.get(f"{base}{path}")
    return parse_page(r.content, r.headers.get("content-type"), str(r.url))


@pytest.mark.parametrize("entry", EXPECTED["seo"], ids=lambda e: e["route"])
async def test_each_seo_page_has_exactly_its_expected_issues(fixture_server, entry):
    url = f"{fixture_server}{entry['route']}"
    found = page_seo_findings(url, await parsed(fixture_server, entry["route"]))
    assert sorted(f.type for f in found) == sorted(set(entry["issues"]) - CRAWL_LEVEL)
    assert all(f.page_url == url for f in found)


@pytest.mark.parametrize("path", ["/ok", "/", "/about", "/seo/dup-title-a", "/latin1", "/special-links"])
async def test_clean_pages_have_no_single_page_issues(fixture_server, path):
    assert page_seo_findings(f"{fixture_server}{path}", await parsed(fixture_server, path)) == []


def page(**fields) -> ParsedPage:
    base = dict(title="T", meta_description="D", h1_count=1, images_missing_alt=[], robots_meta=None,
                canonical=None, links=[], main_text="")
    return ParsedPage(**{**base, **fields})


def test_one_finding_per_image_keyed_by_src():
    found = page_seo_findings("http://a.test/p", page(images_missing_alt=["http://a.test/1.png", "http://a.test/2.png"]))
    assert [(f.type, f.detail_key) for f in found] == [
        ("image_without_alt", "http://a.test/1.png"),
        ("image_without_alt", "http://a.test/2.png"),
    ]


def test_noindex_is_a_token_of_the_robots_meta():
    assert [f.type for f in page_seo_findings("u", page(robots_meta="noindex, nofollow"))] == ["noindex"]
    assert page_seo_findings("u", page(robots_meta="nofollow")) == []
    assert page_seo_findings("u", page(robots_meta="index,follow")) == []


def test_blank_title_and_description_count_as_missing():
    assert {f.type for f in page_seo_findings("u", page(title="", meta_description="  "))} == {
        "missing_title", "missing_meta_description"}


def test_several_h1s_are_not_a_finding():
    assert page_seo_findings("u", page(h1_count=3)) == []


# --- across pages -------------------------------------------------------------

needs_db = pytest.mark.usefixtures("clean_db")


def by_type(drafts: list[FindingDraft], type_: str) -> set[tuple[str, str]]:
    return {(f.page_url, f.detail_key) for f in drafts if f.type == type_}


@needs_db
async def test_duplicate_titles_flag_every_page_in_the_group():
    seed = await seed_crawl()
    a = await add_result(seed, "/a", title="Same")
    b = await add_result(seed, "/b", title="Same")
    await add_result(seed, "/c")
    async with async_session() as s:
        drafts = await crawl_seo_findings(s, seed.crawl_id)
    assert by_type(drafts, "duplicate_title") == {(a, "Same"), (b, "Same")}
    detail = next(f.detail for f in drafts if f.page_url == a)
    assert detail == {"title": "Same", "other_pages": [b]}


@needs_db
async def test_duplicates_only_among_parsed_2xx_pages_of_this_crawl():
    seed = await seed_crawl()
    other = await seed_crawl("b.test")
    await add_result(seed, "/a", title="Same", meta_description="Same desc")
    await add_result(seed, "/error", title="Same", meta_description="Same desc", status_code=404, outcome="broken")
    await add_result(seed, "/redirect-source", parsed=False, status_code=200)
    await add_result(seed, "/redirect-source-2", parsed=False, status_code=200)
    seed_b = Seed(other.crawl_id, other.site_id, {"a.test": seed.domain_ids["a.test"]})  # same host, other crawl
    await add_result(seed_b, "/a-elsewhere", title="Same", meta_description="Same desc")
    async with async_session() as s:
        drafts = await crawl_seo_findings(s, seed.crawl_id)
    assert drafts == []


@needs_db
async def test_duplicate_meta_descriptions():
    seed = await seed_crawl()
    a = await add_result(seed, "/a", meta_description="Shared")
    b = await add_result(seed, "/b", meta_description="Shared")
    async with async_session() as s:
        drafts = await crawl_seo_findings(s, seed.crawl_id)
    assert by_type(drafts, "duplicate_meta_description") == {(a, "Shared"), (b, "Shared")}


@needs_db
async def test_broken_canonical_only_when_the_target_is_broken_in_this_crawl():
    seed = await seed_crawl()
    gone = await add_result(seed, "/gone", status_code=404, outcome="broken", parsed=False)
    fine = await add_result(seed, "/fine")
    p1 = await add_result(seed, "/p1", canonical=gone)
    await add_result(seed, "/p2", canonical=fine)
    await add_result(seed, "/p3", canonical="http://a.test/never-crawled")
    await add_result(seed, "/p4", canonical="http://a.test/p4")  # self-canonical: the usual case
    async with async_session() as s:
        drafts = await crawl_seo_findings(s, seed.crawl_id)
    assert by_type(drafts, "broken_canonical") == {(p1, gone)}
    assert next(f.detail for f in drafts if f.type == "broken_canonical") == {"canonical": gone, "status": 404}
