"""Link extraction and crawl scope (Review Focus 5): only real http(s) links
come out, resolved exactly as a browser would resolve them."""

import httpx

from driftwatch.crawl.links import extract_links, is_internal
from fixture_site.app import MALFORMED, create_app
from fixture_site.expected import EXPECTED

BASE = "http://e.test/dir/page"


def a(*hrefs: str, head: str = "") -> str:
    anchors = "".join(f'<a href="{h}">x</a>' for h in hrefs)
    return f"<html><head>{head}</head><body>{anchors}</body></html>"


def test_ignores_mailto_tel_javascript_and_empty_and_fragment_only():
    html = a("mailto:x@y.com", "tel:+1", "javascript:void(0)", "", "   ", "#top", "data:text/html,hi")
    html += "<a>no href</a><a name=anchor>named</a>"
    assert extract_links(html, BASE) == []


def test_relative_paths_resolved():
    assert extract_links(a("other", "../up", "/root/", "?q=1", "//cdn.e.test/x"), BASE) == [
        "http://e.test/dir/other",
        "http://e.test/up",
        "http://e.test/root",
        "http://e.test/dir/page?q=1",
        "http://cdn.e.test/x",
    ]


def test_base_href_changes_resolution():
    html = a("page", "/abs", head='<base href="/base/">')
    assert extract_links(html, BASE) == ["http://e.test/base/page", "http://e.test/abs"]


def test_base_href_can_point_to_another_host():
    html = a("page", head='<base href="https://other.test/x/">')
    assert extract_links(html, BASE) == ["https://other.test/x/page"]


def test_duplicate_links_collapsed():
    # Three spellings of one URL plus an exact repeat: one result, first-seen order kept.
    html = a("/b", "/a?y=2&x=1", "/a?x=1&y=2#frag", "/a?x=1&y=2&utm_source=n", "/b")
    assert extract_links(html, BASE) == ["http://e.test/b", "http://e.test/a?x=1&y=2"]


def test_html_entities_in_href_are_decoded():
    assert extract_links('<a href="/p?a=1&amp;b=2">x</a>', BASE) == ["http://e.test/p?a=1&b=2"]


def test_malformed_html_still_yields_links():
    assert extract_links(MALFORMED, BASE) == ["http://e.test/ok", "http://e.test/about"]


async def test_fixture_special_links_page_matches_manifest():
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://fixture") as c:
        html = (await c.get("/special-links")).text
    (entry,) = [e for e in EXPECTED["parser_edge_cases"] if e["route"] == "/special-links"]
    assert extract_links(html, "http://fixture/special-links") == ["http://fixture" + p for p in entry["links"]]


def test_is_internal_uses_host_and_port():
    internal = {"127.0.0.1:8800"}
    assert is_internal("http://127.0.0.1:8800/a", internal)
    assert not is_internal("http://127.0.0.1:8801/a", internal)
    assert not is_internal("http://other.test/a", internal)


def test_is_internal_accepts_several_netlocs():
    # The seed's host plus the host its first redirect lands on (apex -> www).
    internal = {"example.com", "www.example.com"}
    assert is_internal("https://www.example.com/x", internal)
    assert not is_internal("https://blog.example.com/x", internal)
