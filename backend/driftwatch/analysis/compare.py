"""Crawl-over-crawl comparison: new, ongoing, fixed, unverified (D21, spec 5.9).

Each finding of the current crawl, by identity (page_url, type, detail_key):
  new        not open in the previous crawl
  ongoing    open in the previous crawl too
Each finding open in the previous crawl but absent now:
  fixed      the evidence that produced it was collected again, and it is gone
  unverified we did not look again (page not reached, capped, error page...),
             so the finding is carried into this crawl, still open
"Open" means new, ongoing or unverified. The previous crawl is the latest
earlier finished crawl of the same site. Carried (unverified) and fixed
findings are stored as rows of the current crawl, so the next comparison only
ever needs the crawl right before it.

"Fixed" needs evidence, not absence: a crawl that stopped early must never make
a problem look solved. `_rechecked` says, per finding type, what evidence that is.
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from driftwatch.models import Finding


class FindingStatus(StrEnum):
    new = "new"
    ongoing = "ongoing"
    fixed = "fixed"
    unverified = "unverified"


OPEN = (FindingStatus.new, FindingStatus.ongoing, FindingStatus.unverified)


@dataclass(frozen=True)
class _Page:
    status_code: int | None
    outcome: str
    parsed: bool  # 2xx and parsed: its links and SEO fields are current
    links: list[str]
    title: str | None
    meta_description: str | None
    canonical: str | None
    response_ms: float | None


class _Evidence:
    """What the current crawl looked at."""

    def __init__(self, pages: dict[str, _Page], ssl_hosts: set[str]):
        self.pages, self.ssl_hosts = pages, ssl_hosts

    def fetched(self, url: str) -> bool:
        page = self.pages.get(url)
        return page is not None and page.outcome != "skipped"

    def parsed(self, url: str) -> _Page | None:
        page = self.pages.get(url)
        return page if page is not None and page.parsed else None


def _link_rechecked(f: Finding, ev: _Evidence) -> bool:
    if f.page_url == f.detail_key:  # the seed, reported on itself
        return ev.fetched(f.page_url)
    page = ev.parsed(f.page_url)
    return page is not None and (f.detail_key not in page.links or ev.fetched(f.detail_key))


def _canonical_rechecked(f: Finding, ev: _Evidence) -> bool:
    page = ev.parsed(f.page_url)
    return page is not None and (page.canonical != f.detail_key or ev.fetched(f.detail_key))


def _duplicate_rechecked(field: str) -> Callable[[Finding, _Evidence], bool]:
    def check(f: Finding, ev: _Evidence) -> bool:
        page = ev.parsed(f.page_url)
        if page is None:
            return False
        if getattr(page, field) != f.detail_key:
            return True  # this page's text changed: it left the group
        return all(ev.parsed(other) for other in f.detail.get("other_pages", []))
    return check


def _healthy_timing(f: Finding, ev: _Evidence) -> bool:
    page = ev.pages.get(f.page_url)
    return page is not None and page.outcome == "ok" and page.response_ms is not None and \
        page.status_code is not None and 200 <= page.status_code < 300


def _page_parsed(f: Finding, ev: _Evidence) -> bool:
    return ev.parsed(f.page_url) is not None


def _url_fetched(f: Finding, ev: _Evidence) -> bool:
    return ev.fetched(f.page_url)


def _ssl_checked(f: Finding, ev: _Evidence) -> bool:
    return urlsplit(f.page_url).netloc in ev.ssl_hosts


# Per type: did this crawl collect what would have produced the finding again?
_RECHECKED: dict[str, Callable[[Finding, _Evidence], bool]] = {
    "broken_link": _link_rechecked,
    "timeout": _link_rechecked,
    "broken_canonical": _canonical_rechecked,
    "duplicate_title": _duplicate_rechecked("title"),
    "duplicate_meta_description": _duplicate_rechecked("meta_description"),
    "missing_title": _page_parsed,
    "missing_meta_description": _page_parsed,
    "missing_h1": _page_parsed,
    "image_without_alt": _page_parsed,
    "noindex": _page_parsed,
    "redirect_chain_too_long": _url_fetched,
    "redirect_loop": _url_fetched,
    "intermittent": _url_fetched,
    "slow_page": _healthy_timing,
    "ssl_expiring": _ssl_checked,
}


def _rechecked(f: Finding, ev: _Evidence) -> bool:
    check = _RECHECKED.get(f.type)
    return check is not None and check(f, ev)  # an unknown type is never "fixed" by default


async def _evidence(session: AsyncSession, crawl_id: int) -> _Evidence:
    rows = await session.execute(text(
        "SELECT url, status_code, outcome, h1_count, links, title, meta_description, canonical, response_ms "
        "FROM page_results WHERE crawl_id = :c"), {"c": crawl_id})
    pages = {
        r.url: _Page(
            status_code=r.status_code, outcome=r.outcome,
            parsed=r.h1_count is not None and r.status_code is not None and 200 <= r.status_code < 300,
            links=r.links or [], title=r.title, meta_description=r.meta_description, canonical=r.canonical,
            response_ms=r.response_ms,
        )
        for r in rows
    }
    hosts = set((await session.execute(text(
        "SELECT host FROM ssl_checks WHERE crawl_id = :c AND not_after IS NOT NULL"), {"c": crawl_id})).scalars())
    return _Evidence(pages, hosts)


async def previous_crawl_id(session: AsyncSession, site_id: int, crawl_id: int) -> int | None:
    return (await session.execute(text(
        "SELECT id FROM crawls WHERE site_id = :s AND id < :c AND status = 'finished' ORDER BY id DESC LIMIT 1"),
        {"s": site_id, "c": crawl_id})).scalar_one_or_none()


async def compare_crawl(session: AsyncSession, site_id: int, crawl_id: int) -> dict[FindingStatus, list[Finding]]:
    """Set the status of this crawl's findings and carry the previous crawl's open
    findings forward as fixed or unverified. Idempotent; does not commit."""
    prev_id = await previous_crawl_id(session, site_id, crawl_id)
    previous: dict[str, Finding] = {}
    if prev_id is not None:
        rows = await session.execute(select(Finding).where(
            Finding.crawl_id == prev_id, (Finding.status.is_(None)) | (Finding.status.in_(OPEN))))
        previous = {f.identity: f for f in rows.scalars()}

    # This crawl's own findings: recorded by record_findings (status NULL), or
    # already compared (new/ongoing) if this runs twice.
    own = (await session.execute(select(Finding).where(
        Finding.crawl_id == crawl_id,
        (Finding.status.is_(None)) | (Finding.status.in_((FindingStatus.new, FindingStatus.ongoing)))))).scalars()
    seen = set()
    for f in own:
        f.status = FindingStatus.ongoing if f.identity in previous else FindingStatus.new
        seen.add(f.identity)

    gone = [f for identity, f in previous.items() if identity not in seen]
    if gone:
        evidence = await _evidence(session, crawl_id)
        carried: list[dict[str, Any]] = [
            {"crawl_id": crawl_id, "page_url": f.page_url, "type": f.type, "detail_key": f.detail_key,
             "detail": f.detail,
             "status": FindingStatus.fixed if _rechecked(f, evidence) else FindingStatus.unverified}
            for f in gone
        ]
        stmt = insert(Finding).values(carried)
        await session.execute(stmt.on_conflict_do_update(
            constraint="uq_findings_crawl_identity", set_={"status": stmt.excluded.status}))
    await session.flush()

    result: dict[FindingStatus, list[Finding]] = {status: [] for status in FindingStatus}
    rows = await session.execute(
        select(Finding).where(Finding.crawl_id == crawl_id).order_by(Finding.page_url, Finding.type)
        .execution_options(populate_existing=True))
    for f in rows.scalars():
        result[FindingStatus(f.status)].append(f)
    return result
