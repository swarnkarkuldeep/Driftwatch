"""Content change detection (Task 7.3, D19)."""

import httpx
import pytest
from sqlalchemy import text

from driftwatch.analysis.content import (
    NOISE_RULES,
    content_hash,
    extract_main_text,
    make_diff,
    normalize_text,
    record_content,
)
from driftwatch.db import async_session
from tests.analysis.helpers import next_crawl, seed_crawl


def main(html: str) -> str:
    return normalize_text(extract_main_text(html))


# --- extraction -------------------------------------------------------------------


def test_blocks_become_lines_and_inline_text_stays_together():
    html = "<body><p>Hello <b>world</b>, again.</p>tail text<ul><li>one</li><li>two</li></ul></body>"
    assert main(html) == "Hello world, again.\ntail text\none\ntwo"


def test_prefers_main_then_article():
    assert main("<body><div>chrome</div><main><p>the content</p></main></body>") == "the content"
    assert main("<body><div>chrome</div><article><p>a post</p></article></body>") == "a post"
    assert main("<body><div>all of it</div></body>") == "all of it"


@pytest.mark.parametrize("html", [
    "<script>var x = 1;</script>", "<style>p { color: red }</style>", "<noscript>enable JS</noscript>",
    "<!-- a comment -->", "<nav>Home | Blog</nav>", "<header>Site name</header>", "<footer>(c) 2026</footer>",
    "<aside>Related posts</aside>", "<div hidden>secret</div>", '<div aria-hidden="true">icon</div>',
    '<div style="display: none">tracking</div>', "<template><p>later</p></template>",
])
def test_non_content_elements_are_dropped(html):
    assert main(f"<body><p>kept</p>{html}</body>") == "kept"


def test_rewrapping_the_html_source_is_not_a_change():
    a = "<body><p>A long paragraph that the author's editor wraps at forty columns.</p></body>"
    b = "<body>\n  <p>\n    A long paragraph that the author's editor\n    wraps at forty columns.\n  </p>\n</body>"
    assert main(a) == main(b) == "A long paragraph that the author's editor wraps at forty columns."


def test_malformed_and_empty_html_do_not_raise():
    assert main("") == ""
    assert main("<p>unclosed <b>tags <div>everywhere") == "unclosed tags\neverywhere"


# --- noise rules ----------------------------------------------------------------------

# One example per rule. test_every_noise_rule_has_a_test fails if a rule is added without one.
EXAMPLES = {
    "iso_datetime": "2026-12-16T21:30:05.123456+05:30",
    "iso_date": "2026-12-16",
    "clock_time": "9:42 PM",
    "relative_time": "5 minutes ago",
    "just_now": "just now",
    "month_name_date": "December 16, 2026",
    "day_month_name_date": "16 Dec 2026",
    "numeric_date": "16/12/2026",
}


def test_every_noise_rule_has_a_test():
    assert {rule.name for rule in NOISE_RULES} == set(EXAMPLES)


@pytest.mark.parametrize("rule", NOISE_RULES, ids=lambda r: r.name)
def test_noise_rule_removes_its_pattern(rule):
    assert normalize_text(f"Updated {EXAMPLES[rule.name]} by staff") == "Updated by staff"
    assert rule.reason  # every rule says why it exists


def test_whitespace_only_change_ignored():
    assert normalize_text("a   b\n\n\n  c  ") == normalize_text("a b\nc")


def test_numbers_that_are_not_dates_are_kept():
    assert normalize_text("Price 1299, version 2.4, call 555-1234") == "Price 1299, version 2.4, call 555-1234"


def test_noise_only_change_same_hash_on_fixture(fixture_server):
    with httpx.Client() as c:
        a, b = (c.get(f"{fixture_server}/noise").text for _ in range(2))
    assert a != b  # the raw pages differ (timestamp, script)
    assert content_hash(main(a)) == content_hash(main(b))


def test_real_change_new_hash_and_diff_contains_new_line(fixture_server):
    with httpx.Client() as c:
        before = main(c.get(f"{fixture_server}/changing").text)
        c.post(f"{fixture_server}/__mutate", params={"fix": "changing"})
        after = main(c.get(f"{fixture_server}/changing").text)
    assert content_hash(before) != content_hash(after)
    diff = make_diff(before, after)
    assert "-This is version 1 of the changing page." in diff
    assert "+This is version 2 of the changing page." in diff


# --- snapshots ------------------------------------------------------------------------

pytestmark_db = pytest.mark.usefixtures("clean_db")


async def record(seed, url: str, body: str):
    async with async_session() as s:
        change = await record_content(s, site_id=seed.site_id, crawl_id=seed.crawl_id, url=url, main_text=body)
        await s.commit()
    return change


async def snapshots() -> list:
    async with async_session() as s:
        return list((await s.execute(text("SELECT crawl_id, url, text, diff FROM content_snapshots ORDER BY id"))).all())


@pytestmark_db
async def test_first_snapshot_is_stored_but_is_not_a_change():
    seed = await seed_crawl()
    assert await record(seed, "http://a.test/p", "Hello") is None
    assert [(r.text, r.diff) for r in await snapshots()] == [("Hello", None)]


@pytestmark_db
async def test_unchanged_page_stores_nothing():
    seed = await seed_crawl()
    await record(seed, "http://a.test/p", "Hello\nworld")
    seed = await next_crawl(seed)
    assert await record(seed, "http://a.test/p", "Hello   world 10:42" .replace("   ", "\n")) is None
    assert len(await snapshots()) == 1


@pytestmark_db
async def test_change_stores_a_snapshot_with_its_diff():
    seed = await seed_crawl()
    await record(seed, "http://a.test/p", "Hello\nworld")
    seed = await next_crawl(seed)
    change = await record(seed, "http://a.test/p", "Hello\nthere")
    assert change is not None and change.url == "http://a.test/p"
    assert "-world" in change.diff and "+there" in change.diff
    rows = await snapshots()
    assert [(r.crawl_id, r.text) for r in rows][-1] == (seed.crawl_id, "Hello\nthere")
    assert rows[-1].diff == change.diff


@pytestmark_db
async def test_compares_with_the_latest_snapshot_only():
    seed = await seed_crawl()
    for body in ("v1", "v2", "v2", "v1"):
        await record(seed, "http://a.test/p", body)
        seed = await next_crawl(seed)
    assert [r.text for r in await snapshots()] == ["v1", "v2", "v1"]
