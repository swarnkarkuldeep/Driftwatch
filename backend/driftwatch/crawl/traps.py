"""Crawl-trap guard: decide whether a discovered URL may join the crawl (D10).

Two layers:
- `check_static`: rules that need only the URL and its depth (pure, cheap).
- `admit`: adds the rules that need to know what the crawl already holds
  (query variants per path, the page cap). Those counts come from the jobs
  table, never from memory, because several worker processes add jobs to the
  same crawl and only the database sees all of them.
"""

import enum
from collections import Counter
from urllib.parse import urlsplit

from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from driftwatch.config import Settings
from driftwatch.crawl.normalize import path_key
from driftwatch.models import Crawl


class TrapReason(enum.StrEnum):
    too_deep = "too_deep"
    too_long = "too_long"
    repeating_segments = "repeating_segments"
    query_variants = "query_variants"
    page_cap = "page_cap"


# A path segment seen this many times means the URL is looping (a/b/a/b/a/b),
# typically relative links resolving against an ever-longer path.
MAX_SEGMENT_REPEATS = 2


def check_static(normalized_url: str, depth: int, *, max_depth: int, max_url_length: int) -> TrapReason | None:
    if depth > max_depth:
        return TrapReason.too_deep
    if len(normalized_url) > max_url_length:
        return TrapReason.too_long
    segments = [s for s in urlsplit(normalized_url).path.split("/") if s]
    if segments and max(Counter(segments).values()) > MAX_SEGMENT_REPEATS:
        return TrapReason.repeating_segments
    return None


# One pass over the crawl's jobs answers all three questions admission needs.
_CRAWL_COUNTS = text(
    """
    SELECT
        count(*) AS total,
        count(*) FILTER (
            WHERE path_key = :path_key
              AND strpos(normalized_url, '?') > 0
              AND normalized_url <> :url
        ) AS other_query_variants,
        coalesce(bool_or(normalized_url = :url), false) AS already_queued
    FROM jobs
    WHERE crawl_id = :crawl_id
    """
)


async def admit(
    session: AsyncSession,
    *,
    crawl_id: int,
    normalized_url: str,
    depth: int,
    settings: Settings,
) -> TrapReason | None:
    """None if the URL may be enqueued; otherwise why not.

    A URL the crawl already holds is admitted: it is a duplicate, and the unique
    constraint turns its insert into a no-op (D4). Hitting the page cap marks the
    crawl `capped`. Does not commit; call it in the transaction that enqueues.

    The counts are read, then the caller inserts: with several workers adding
    jobs at once, each can pass the check before seeing the others' inserts, so
    the caps can be overshot by roughly one page's worth of links per concurrent
    worker. They are safety bounds, not exact quotas (D10 explains the trade-off).
    """
    reason = check_static(
        normalized_url, depth, max_depth=settings.max_depth, max_url_length=settings.max_url_length
    )
    if reason is not None:
        return reason

    row = (
        await session.execute(
            _CRAWL_COUNTS,
            {"crawl_id": crawl_id, "url": normalized_url, "path_key": path_key(normalized_url)},
        )
    ).one()
    if row.already_queued:
        return None
    if "?" in normalized_url and row.other_query_variants >= settings.max_query_variants:
        return TrapReason.query_variants
    if row.total >= settings.max_pages:
        await session.execute(update(Crawl).where(Crawl.id == crawl_id).values(capped=True))
        return TrapReason.page_cap
    return None
