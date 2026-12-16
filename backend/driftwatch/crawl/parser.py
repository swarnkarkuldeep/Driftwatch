"""Parse a fetched HTML page into the fields the checks need (Review Focus 4).

Never raises on page content: bytes are decoded with `errors="replace"`, and
Lexbor (selectolax) parses broken HTML the way a browser does, building a tree
from whatever it gets.
"""

import codecs
import re
from dataclasses import dataclass, field

from selectolax.lexbor import LexborHTMLParser

from driftwatch.crawl.links import effective_base, links_from_tree
from driftwatch.crawl.normalize import normalize_url

# Where a page declares its own encoding: <meta charset="x"> or
# <meta http-equiv="Content-Type" content="text/html; charset=x">. Browsers look
# only at the first 1024 bytes for it, and so do we.
_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_.:-]+)""", re.I)
_HEADER_CHARSET = re.compile(r"charset\s*=\s*[\"']?([A-Za-z0-9_.:-]+)", re.I)
_UTF8_BOM = b"\xef\xbb\xbf"
_NOT_TEXT = "script, style, noscript, template"


@dataclass
class ParsedPage:
    title: str | None
    meta_description: str | None
    h1_count: int
    images_missing_alt: list[str] = field(default_factory=list)  # src of each <img> with no alt attribute
    robots_meta: str | None = None  # <meta name="robots"> content, lower-cased
    canonical: str | None = None  # absolute, normalized
    links: list[str] = field(default_factory=list)  # from <a href>, absolute, normalized, unique
    main_text: str = ""  # visible text, whitespace collapsed (Phase 7 refines this)


def parse_page(body: bytes, content_type: str | None, base_url: str) -> ParsedPage:
    tree = LexborHTMLParser(decode_html(body, content_type))
    base = effective_base(tree, base_url)

    title_node = tree.css_first("title")
    meta = _meta_contents(tree)
    canonical = None
    for link in tree.css("link[rel][href]"):
        if "canonical" in (link.attributes.get("rel") or "").lower().split():
            canonical = normalize_url(link.attributes.get("href") or "", base=base)
            break

    missing_alt = []
    for img in tree.css("img"):
        if "alt" not in img.attributes:
            src = (img.attributes.get("src") or "").strip()
            missing_alt.append((normalize_url(src, base=base) or src) if src else "")

    links = links_from_tree(tree, base_url)
    main_text = _visible_text(tree)  # last: it removes script/style nodes from the tree
    return ParsedPage(
        title=_clean(title_node.text() if title_node else None),
        meta_description=_clean(meta.get("description")),
        h1_count=len(tree.css("h1")),
        images_missing_alt=missing_alt,
        robots_meta=_clean(meta.get("robots"), lower=True),
        canonical=canonical,
        links=links,
        main_text=main_text,
    )


def decode_html(body: bytes, content_type: str | None) -> str:
    """Bytes to text, choosing the encoding the way browsers do, in order:
    a UTF-8 byte-order mark, the Content-Type header's charset, a <meta> charset
    in the first 1024 bytes, else UTF-8. Undecodable bytes become U+FFFD."""
    if body.startswith(_UTF8_BOM):
        return body[len(_UTF8_BOM):].decode("utf-8", errors="replace")
    candidates = []
    if content_type and (m := _HEADER_CHARSET.search(content_type)):
        candidates.append(m.group(1))
    if m := _META_CHARSET.search(body[:1024]):
        candidates.append(m.group(1).decode("ascii", errors="ignore"))
    for name in candidates:
        try:
            codecs.lookup(name)
        except LookupError:
            continue  # a charset name we do not know: try the next source
        return body.decode(name, errors="replace")
    return body.decode("utf-8", errors="replace")


def _meta_contents(tree: LexborHTMLParser) -> dict[str, str]:
    """name -> content for <meta name=...>, names lower-cased, first occurrence wins."""
    found: dict[str, str] = {}
    for node in tree.css("meta[name]"):
        name = (node.attributes.get("name") or "").strip().lower()
        if name and name not in found:
            found[name] = node.attributes.get("content") or ""
    return found


def _visible_text(tree: LexborHTMLParser) -> str:
    root = tree.body
    if root is None:
        return ""
    for node in root.css(_NOT_TEXT):
        node.decompose()
    return " ".join(root.text(separator=" ").split())


def _clean(value: str | None, *, lower: bool = False) -> str | None:
    """Collapse whitespace; an empty value counts as missing."""
    if value is None:
        return None
    value = " ".join(value.split())
    if not value:
        return None
    return value.lower() if lower else value
