"""Link extraction and crawl scope.

Only `<a href>` links are followed. Images, scripts and stylesheets are page
resources, not pages; checking them is out of scope.
"""

from urllib.parse import urljoin, urlsplit

from selectolax.lexbor import LexborHTMLParser

from driftwatch.crawl.normalize import normalize_url


def extract_links(html: str, base_url: str) -> list[str]:
    """Absolute, normalized link targets in document order, without duplicates.

    Relative links resolve against `<base href>` if the page has one (the first
    one counts, as in browsers), else against `base_url`, the URL the page was
    fetched from. Dropped: empty and fragment-only hrefs (same page), and
    anything `normalize_url` rejects (mailto:, tel:, javascript:, data:, ...).
    Lexbor parses HTML the way browsers do, so malformed markup still yields
    its links instead of raising.
    """
    return links_from_tree(LexborHTMLParser(html), base_url)


def effective_base(tree: LexborHTMLParser, base_url: str) -> str:
    """The URL relative links resolve against: the first `<base href>`, else the page URL."""
    base = tree.css_first("base[href]")
    if base is None:
        return base_url
    return urljoin(base_url, (base.attributes.get("href") or "").strip())


def links_from_tree(tree: LexborHTMLParser, base_url: str) -> list[str]:
    """`extract_links` on an already-parsed document (the page parser reuses its tree)."""
    base_url = effective_base(tree, base_url)
    seen: dict[str, None] = {}  # a dict keeps first-seen order
    for anchor in tree.css("a[href]"):
        href = (anchor.attributes.get("href") or "").strip()
        if not href or href.startswith("#"):
            continue
        url = normalize_url(href, base=base_url)
        if url is not None:
            seen.setdefault(url, None)
    return list(seen)


def is_internal(normalized_url: str, internal_netlocs: set[str]) -> bool:
    """True if the URL is on one of the crawl's own sites.

    Scope is the netloc (host and port), not the host alone: 127.0.0.1:8800 and
    127.0.0.1:8801 are different sites. `internal_netlocs` must be in normalized
    form (lower case, default port dropped), as `normalize_url` produces.
    """
    return urlsplit(normalized_url).netloc in internal_netlocs
