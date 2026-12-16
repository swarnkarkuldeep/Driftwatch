"""URL normalization rules. Each case is one rule: two spellings of the same page
must normalize to the same string, or the crawler fetches the page twice (D9)."""

import pytest

from driftwatch.crawl.normalize import normalize_url, path_key

CASES = [
    # scheme and host are case-insensitive; the path is not
    ("HTTP://Example.COM/A", "http://example.com/A"),
    # default ports dropped, other ports kept
    ("http://example.com:80/", "http://example.com/"),
    ("https://example.com:443/x", "https://example.com/x"),
    ("http://example.com:8080/", "http://example.com:8080/"),
    # empty path is "/"
    ("http://example.com", "http://example.com/"),
    # fragment never reaches the server
    ("http://e.com/a#section", "http://e.com/a"),
    # query parameters sorted by key
    ("http://e.com/p?b=2&a=1", "http://e.com/p?a=1&b=2"),
    # repeated keys keep their relative order (the app may treat them as a list)
    ("http://e.com/p?a=2&b=0&a=1", "http://e.com/p?a=2&a=1&b=0"),
    # tracking parameters stripped, case-insensitively
    ("http://e.com/p?utm_source=x&a=1&gclid=z&fbclid=y", "http://e.com/p?a=1"),
    ("http://e.com/p?UTM_Campaign=x&a=1", "http://e.com/p?a=1"),
    # a lone tracking parameter leaves no trailing "?"
    ("http://e.com/p?utm_medium=email", "http://e.com/p"),
    # empty pairs dropped, empty values kept
    ("http://e.com/p?&a=1&&", "http://e.com/p?a=1"),
    ("http://e.com/p?a=", "http://e.com/p?a="),
    ("http://e.com/p?", "http://e.com/p"),
    # trailing slash removed, except the root
    ("http://e.com/about/", "http://e.com/about"),
    ("http://e.com/", "http://e.com/"),
    # dot segments resolved
    ("http://e.com/a/./b/../c", "http://e.com/a/c"),
    ("http://e.com/../x", "http://e.com/x"),
    # percent-encoding: unreserved characters decoded, escapes upper-cased,
    # reserved escapes kept, unsafe characters encoded as UTF-8
    ("http://e.com/%7euser", "http://e.com/~user"),
    ("http://e.com/a%2fb", "http://e.com/a%2Fb"),
    ("http://e.com/a b", "http://e.com/a%20b"),
    ("http://e.com/café", "http://e.com/caf%C3%A9"),
    ("http://e.com/p?q=a%2bb&r=%41", "http://e.com/p?q=a%2Bb&r=A"),
    # surrounding whitespace ignored
    ("  http://e.com/a \n", "http://e.com/a"),
    # IPv6 literal keeps its brackets
    ("http://[::1]:8080/x", "http://[::1]:8080/x"),
]


@pytest.mark.parametrize(("raw", "expected"), CASES)
def test_normalize(raw, expected):
    assert normalize_url(raw) == expected


RELATIVE = [
    ("other", "http://e.com/dir/other"),
    ("../x", "http://e.com/x"),
    ("/abs/", "http://e.com/abs"),
    ("//cdn.e.com/x", "http://cdn.e.com/x"),
    ("?q=1", "http://e.com/dir/page?q=1"),
    ("HTTPS://Other.com", "https://other.com/"),
]


@pytest.mark.parametrize(("href", "expected"), RELATIVE)
def test_relative_resolved_against_base(href, expected):
    assert normalize_url(href, base="http://e.com/dir/page") == expected


@pytest.mark.parametrize(
    "raw",
    [
        "mailto:x@y.com",
        "javascript:void(0)",
        "tel:1",
        "ftp://e.com/",
        "data:text/html,hi",
        "http://",
        "http://[::1",
        "http://e.com:99999/",
        "",
        # credentials in a URL are never stored or requested
        "http://user:pw@e.com/",
    ],
)
def test_rejected(raw):
    assert normalize_url(raw) is None


@pytest.mark.parametrize("raw", [c[0] for c in CASES])
def test_idempotent(raw):
    once = normalize_url(raw)
    assert normalize_url(once) == once


def test_path_key_is_netloc_and_path_without_query():
    assert path_key("http://e.com:8080/a/b?x=1") == "e.com:8080/a/b"
    assert path_key("http://e.com/") == "e.com/"
