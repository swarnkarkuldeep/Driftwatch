"""SEO checks (D17).

Single-page checks look at one parsed page. Cross-page checks (duplicates, a
canonical pointing at a broken page) need the whole crawl, so they run in SQL
over `page_results` once the crawl has finished.

Only parsed 2xx pages are checked. The fetcher also reads the HTML of error
pages, but a 404 page's missing description is not a problem anyone should fix.
"Parsed" is marked by `h1_count IS NOT NULL`: every parsed page has a count,
and rows without content (redirect sources, non-HTML, external links) have NULL.
"""

from dataclasses import dataclass, field
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class FindingDraft:
    """A finding before it is stored. (page_url, type, detail_key) is its identity
    (spec 5.9): the same three values in two crawls mean the same problem."""

    page_url: str  # the page the problem is on (for a broken link: the page with the link)
    type: str
    detail_key: str = ""  # tells apart several findings of one type on one page; "" if there can be only one
    detail: dict[str, Any] = field(default_factory=dict, compare=False)  # for display; not identity


class SeoFields(Protocol):
    """What the checks read: a ParsedPage, or a PageResult row read back from the database."""

    title: str | None
    meta_description: str | None
    h1_count: int | None
    images_missing_alt: list[str] | None
    robots_meta: str | None


def page_seo_findings(url: str, page: SeoFields) -> list[FindingDraft]:
    found = []
    if not (page.title or "").strip():
        found.append(FindingDraft(url, "missing_title"))
    if not (page.meta_description or "").strip():
        found.append(FindingDraft(url, "missing_meta_description"))
    if page.h1_count == 0:
        found.append(FindingDraft(url, "missing_h1"))
    for src in page.images_missing_alt or []:
        found.append(FindingDraft(url, "image_without_alt", src, {"src": src}))
    tokens = {t.strip() for t in (page.robots_meta or "").lower().split(",")}
    if "noindex" in tokens:
        found.append(FindingDraft(url, "noindex", "", {"robots": page.robots_meta}))
    return found


# Which rows get SEO checks; `r` is the page_results alias in each query.
_CHECKED = "r.crawl_id = :c AND r.kind = 'page' AND r.status_code BETWEEN 200 AND 299 AND r.h1_count IS NOT NULL"

_DUPLICATES = """
    SELECT r.{col} AS value, array_agg(r.url ORDER BY r.url) AS pages
      FROM page_results r
     WHERE {checked} AND coalesce(btrim(r.{col}), '') <> ''
     GROUP BY r.{col}
    HAVING count(*) > 1
"""

# The canonical target was fetched in this crawl and is broken. A target we never
# fetched is not reported: we do not know that it is broken.
_BROKEN_CANONICAL = f"""
    SELECT r.url, r.canonical, t.status_code, t.error
      FROM page_results r
      JOIN page_results t ON t.crawl_id = r.crawl_id AND t.url = r.canonical
     WHERE {_CHECKED}
       AND t.outcome = 'broken'
     ORDER BY r.url
"""


async def crawl_seo_findings(session: AsyncSession, crawl_id: int) -> list[FindingDraft]:
    found: list[FindingDraft] = []
    for col, type_, key in (("title", "duplicate_title", "title"),
                            ("meta_description", "duplicate_meta_description", "description")):
        rows = await session.execute(text(_DUPLICATES.format(col=col, checked=_CHECKED)), {"c": crawl_id})
        for value, pages in rows:
            for url in pages:
                others = [p for p in pages if p != url]
                found.append(FindingDraft(url, type_, value, {key: value, "other_pages": others}))
    for url, canonical, status, error in await session.execute(text(_BROKEN_CANONICAL), {"c": crawl_id}):
        found.append(FindingDraft(url, "broken_canonical", canonical,
                                  {"canonical": canonical, "status": status if status is not None else error}))
    return found
