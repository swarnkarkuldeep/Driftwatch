"""Page parsing (Review Focus 4): decode bytes correctly, extract SEO fields and
links, and never raise, whatever the page looks like."""

import httpx
import pytest

from driftwatch.analysis.content import normalize_text
from driftwatch.crawl.parser import ParsedPage, parse_page
from fixture_site.app import MALFORMED, create_app

BASE = "http://e.test/page"


async def fixture_page(path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://fixture") as c:
        return await c.get(path)


def test_extracts_seo_fields():
    html = b"""<html><head>
      <title>  Hello  </title>
      <meta name="Description" content="About hello.">
      <meta name="robots" content="NOINDEX, follow">
      <link rel="canonical" href="/canonical/">
    </head><body><h1>A</h1><h1>B</h1><a href="/x">x</a></body></html>"""
    p = parse_page(html, "text/html; charset=utf-8", BASE)
    assert p.title == "Hello"
    assert p.meta_description == "About hello."
    assert p.robots_meta == "noindex, follow"
    assert p.canonical == "http://e.test/canonical"
    assert p.h1_count == 2
    assert p.links == ["http://e.test/x"]


def test_missing_fields_are_none():
    p = parse_page(b"<html><head><title>  </title></head><body></body></html>", "text/html", BASE)
    assert (p.title, p.meta_description, p.robots_meta, p.canonical, p.h1_count) == (None, None, None, None, 0)


async def test_latin1_page_decoded():
    r = await fixture_page("/latin1")
    p = parse_page(r.content, r.headers["content-type"], "http://fixture/latin1")
    assert p.title == "Latin-1 page"
    assert "Café crème" in p.main_text


def test_meta_charset_used_when_header_has_none():
    body = '<html><head><meta charset="iso-8859-1"><title>Résumé</title></head></html>'.encode("latin-1")
    assert parse_page(body, "text/html", BASE).title == "Résumé"


def test_header_charset_wins_over_meta():
    body = '<html><head><meta charset="iso-8859-1"><title>Résumé</title></head></html>'.encode("utf-8")
    assert parse_page(body, "text/html; charset=utf-8", BASE).title == "Résumé"


def test_unknown_charset_falls_back_to_utf8():
    body = "<title>Résumé</title>".encode()
    assert parse_page(body, "text/html; charset=klingon", BASE).title == "Résumé"


def test_invalid_bytes_replaced_not_raised():
    p = parse_page(b"<title>bad \xff\xfe bytes</title>", "text/html; charset=utf-8", BASE)
    assert p.title.startswith("bad ") and p.title.endswith(" bytes")


def test_malformed_html_does_not_raise():
    p = parse_page(MALFORMED.encode(), "text/html", "http://fixture/malformed")
    assert p.title == "Malformed page"
    assert p.links == ["http://fixture/ok", "http://fixture/about"]


@pytest.mark.parametrize(
    "body",
    [b"", b"\x00\xff<", b"<" * 5000, b"<html><body><a href='\x00\x01'>x</a><img alt", b"\xef\xbb\xbf<title>BOM</title>"],
)
def test_hostile_bytes_never_raise(body):
    assert isinstance(parse_page(body, None, BASE), ParsedPage)


def test_empty_body_returns_empty_page():
    assert parse_page(b"", "text/html", BASE) == ParsedPage(
        title=None, meta_description=None, h1_count=0, images_missing_alt=[], robots_meta=None,
        canonical=None, links=[], main_text="",
    )


def test_images_missing_alt_counts_empty_alt_as_ok():
    html = b'<img src="/a.png" alt="A"><img src="/b.png" alt=""><img src="/c.png"><img>'
    # alt="" is the correct markup for a decorative image; only a missing attribute is a problem.
    assert parse_page(html, "text/html", BASE).images_missing_alt == ["http://e.test/c.png", ""]


def test_main_text_skips_scripts_and_styles_one_line_per_block():
    # main_text keeps block structure (a line per paragraph) for line diffs;
    # whitespace and noise are normalized later by content.normalize_text (D19).
    html = b"<body><style>p{}</style><p>One\n\n  two</p><script>var x=1;</script><noscript>no</noscript><p>three</p></body>"
    assert normalize_text(parse_page(html, "text/html", BASE).main_text) == "One two\nthree"
