"""Content change detection (D19, spec 5.7): extract, strip noise, hash, diff.

1. Extract the page's main text as lines (one per block element), leaving out
   what is not content: scripts and styles, site chrome (nav, header, footer,
   aside), hidden elements. Prefer <main>, then <article>, then <body>.
2. Normalize: remove a short, explicit list of noise patterns (dates, times,
   "5 minutes ago": text that changes on every request without the page
   changing), collapse whitespace, drop empty lines.
3. Hash the result (sha256). Same hash as the last snapshot: no change, nothing
   stored. Different: store the new text with a line diff against the old.

No fuzzy similarity and no ML: every rule is one line that says what it removes
and why, so a false "changed" or "unchanged" can be traced to a rule.
"""

import difflib
import hashlib
import re
from dataclasses import dataclass

from selectolax.lexbor import LexborHTMLParser
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# --- extraction ---------------------------------------------------------------------

# Not text a reader sees, or not this page's own content. Each line: what, and why.
DROP = ", ".join([
    "script", "style", "noscript", "template",  # code and markup, not text (comments are never text)
    "nav", "header", "footer", "aside",  # site chrome: a new menu item or a footer year is not a page change
    "[hidden]", '[aria-hidden="true"]',  # hidden from readers
])
_DISPLAY_NONE = re.compile(r"display\s*:\s*none", re.IGNORECASE)  # hidden by inline style (e.g. tracking pixels)

# Block elements start a new line, so a line diff shows which paragraph changed.
BLOCKS = ", ".join([
    "p", "div", "section", "article", "main", "blockquote", "pre", "address", "form", "figure", "figcaption",
    "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "dl", "dt", "dd", "table", "tr", "td", "th", "br", "hr",
])


_BLOCK_BREAK = "\u2029"  # Unicode paragraph separator: never part of HTML source whitespace
_HTML_SPACE = re.compile(r"[ \t\n\r\f]+")  # what HTML treats as whitespace (not NBSP, which is content)


def main_text_from_tree(tree: LexborHTMLParser) -> str:
    """The main content as text, one line per block. Modifies the tree (removes nodes).

    A newline in the HTML source is just a space when rendered, so source
    whitespace is collapsed first; only block boundaries become line breaks.
    Otherwise re-wrapping the HTML source would look like a content change."""
    body = tree.body
    if body is None:
        return ""
    for node in body.css(DROP):
        node.decompose()
    for node in body.css("[style]"):
        if _DISPLAY_NONE.search(node.attributes.get("style") or ""):
            node.decompose()
    root = body.css_first("main") or body.css_first("article") or body
    for node in root.css(BLOCKS):
        node.insert_before(_BLOCK_BREAK)
        node.insert_after(_BLOCK_BREAK)
    return _HTML_SPACE.sub(" ", root.text(separator="")).replace(_BLOCK_BREAK, "\n")


def extract_main_text(html: str) -> str:
    return main_text_from_tree(LexborHTMLParser(html))


# --- noise rules --------------------------------------------------------------------


@dataclass(frozen=True)
class NoiseRule:
    name: str
    pattern: re.Pattern[str]
    reason: str


_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
          r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")


def _rule(name: str, pattern: str, reason: str) -> NoiseRule:
    return NoiseRule(name, re.compile(pattern, re.IGNORECASE), reason)


# Applied in this order (longer patterns first, so a datetime is not half-removed as a date).
NOISE_RULES: list[NoiseRule] = [
    _rule("iso_datetime", r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?",
          "generation timestamps ('Generated at 2026-12-16T21:30:05')"),
    _rule("iso_date", r"\b\d{4}-\d{2}-\d{2}\b", "'last updated' and build dates"),
    _rule("month_name_date", rf"\b{_MONTH}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}\b",
          "dates written out, US order ('December 16, 2026')"),
    _rule("day_month_name_date", rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}\.?,?\s+\d{{4}}\b",
          "dates written out, day first ('16 Dec 2026')"),
    _rule("numeric_date", r"\b\d{1,2}/\d{1,2}/(?:\d{4}|\d{2})\b",
          "slash dates ('16/12/2026'); slashes only, so version numbers like 1.2.10 survive"),
    _rule("relative_time", r"\b(?:\d+|an?|one)\s+(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|weeks?|months?|years?)\s+ago\b",
          "relative times ('5 minutes ago') change with every visit"),
    _rule("just_now", r"\bjust now\b", "relative time for 'less than a minute ago'"),
    _rule("clock_time", r"\b\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]\.?m\.?)?(?![\w:])",
          "clocks and 'updated at 9:42 PM'"),
]
_SPACES = re.compile(r"\s+")


def normalize_text(raw: str) -> str:
    """Noise rules applied, whitespace collapsed within each line, empty lines dropped."""
    lines = []
    for line in raw.splitlines():
        for rule in NOISE_RULES:
            line = rule.pattern.sub(" ", line)
        line = _SPACES.sub(" ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def content_hash(normalized: str) -> str:
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def make_diff(old: str, new: str) -> str:
    """A unified line diff, two lines of context."""
    return "\n".join(difflib.unified_diff(old.splitlines(), new.splitlines(), "before", "after", n=2, lineterm=""))


# --- snapshots ----------------------------------------------------------------------


@dataclass(frozen=True)
class ContentChange:
    url: str
    diff: str


_LAST = text(
    "SELECT content_hash, text FROM content_snapshots WHERE site_id = :s AND url = :u ORDER BY id DESC LIMIT 1"
)
_INSERT = text(
    "INSERT INTO content_snapshots (site_id, crawl_id, url, content_hash, text, diff) "
    "VALUES (:s, :c, :u, :h, :t, :d)"
)


async def record_content(
    session: AsyncSession, *, site_id: int, crawl_id: int, url: str, main_text: str
) -> ContentChange | None:
    """Compare the page with its last snapshot. Returns the change, or None when the
    content is unchanged or this is the page's first snapshot. Does not commit: the
    worker calls it in the transaction that completes the page's job.

    No race on "the last snapshot": a site has at most one running crawl, and a
    crawl fetches each URL once."""
    normalized = normalize_text(main_text)
    digest = content_hash(normalized)
    last = (await session.execute(_LAST, {"s": site_id, "u": url})).one_or_none()
    if last is not None and last.content_hash == digest:
        return None
    diff = make_diff(last.text, normalized) if last is not None else None
    await session.execute(_INSERT, {"s": site_id, "c": crawl_id, "u": url, "h": digest, "t": normalized, "d": diff})
    return ContentChange(url, diff) if diff is not None else None
