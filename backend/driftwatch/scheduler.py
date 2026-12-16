"""Scheduling crawls: due sites get exactly one crawl each (D23, spec 10a item 5).

A site is due when it is enabled and no crawl of it started within its
interval. Fixed intervals only (every 6 h, daily), no cron expressions.

Duplicate-free without any lock of our own:
- The due check and the insert are ONE statement (INSERT ... SELECT ... WHERE
  due). Its snapshot is taken when it starts, so a crawl another scheduler
  committed before then is seen, and the site is no longer due.
- Two inserts running at the same moment are stopped by the partial unique
  index (one running crawl per site): the second waits for the first to
  commit, then hits ON CONFLICT DO NOTHING and is skipped.
- Sites are taken in id order, so concurrent schedulers queue on the same rows
  in the same order and cannot deadlock.
The crawl and its seed job are inserted in the same transaction.

A site being deleted (D29): the insert locks the site row FOR KEY SHARE. If a
delete holds it, the insert waits; when the delete commits, Postgres re-checks
the row, finds it gone, and the insert selects nothing. The site is skipped and
the rest of the tick goes on. (Without the lock, the foreign-key check would
fail instead and roll back the whole tick, other sites' crawls included.)
"""

import asyncio
import logging
from urllib.parse import urlsplit

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from driftwatch.config import Settings
from driftwatch.crawl.normalize import normalize_url, path_key
from driftwatch.db import async_session
from driftwatch.models import JobKind, Site
from driftwatch.queue.enqueue import enqueue_job, get_or_create_domain

log = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 86_400

_DUE = """
    s.enabled
    AND NOT EXISTS (SELECT 1 FROM crawls c
                     WHERE c.site_id = s.id
                       AND (c.status = 'running'
                            OR c.started_at > clock_timestamp() - make_interval(secs => s.interval_seconds)))
"""

_START = text(
    f"""
    INSERT INTO crawls (site_id, status, internal_netlocs)
    SELECT s.id, 'running', ARRAY[:netloc] FROM sites s
     WHERE s.id = :site AND (:force OR ({_DUE}))
       FOR KEY SHARE OF s
    ON CONFLICT (site_id) WHERE status = 'running' DO NOTHING
    RETURNING id
    """
)


async def add_site(
    session: AsyncSession, url: str, *, interval_seconds: int = DEFAULT_INTERVAL_SECONDS, enabled: bool = True,
    name: str | None = None,
) -> Site:
    """Store a site to monitor. Raises ValueError for a URL we cannot crawl. Does not commit."""
    normalized = normalize_url(url)
    if normalized is None:
        raise ValueError(f"not a crawlable http(s) URL: {url!r}")
    if interval_seconds < 60:
        raise ValueError("interval must be at least 60 seconds")
    site = Site(url=normalized, name=name or urlsplit(normalized).netloc, interval_seconds=interval_seconds,
                enabled=enabled)
    session.add(site)
    await session.flush()
    return site


async def delete_site(session: AsyncSession, site_id: int) -> bool:
    """Delete a site and everything it owns, cancelling a running crawl first (D29).
    False if there is no such site. Does not commit: the caller commits once, so
    every other transaction sees either the whole site or none of it.

    1. Lock the site row (FOR UPDATE). A scheduler or "crawl now" inserting a crawl
       for it takes a KEY SHARE lock on the same row and waits; after we commit it
       finds the row gone and inserts nothing (see _START).
    2. Cancel its running crawl: pending jobs become dead, so no worker claims them,
       and the crawl is marked failed. Invisible to others (same transaction), but it
       states the intent, and holding these job rows makes a concurrent claim skip them.
    3. Delete the site row. Foreign keys cascade: sites -> crawls, content_snapshots;
       crawls -> jobs, page_results, findings, ssl_checks, content_snapshots. Domain
       rows (rate limits, robots.txt cache) are shared between sites and stay.

    A worker mid-fetch on one of its jobs is fenced out: its complete_job finds no
    running job owned by it and returns False, and it writes nothing (D14).
    """
    locked = (await session.execute(
        text("SELECT id FROM sites WHERE id = :s FOR UPDATE"), {"s": site_id})).scalar_one_or_none()
    if locked is None:
        return False
    await session.execute(text(
        "UPDATE jobs SET status = 'dead', lease_expires_at = NULL WHERE status = 'pending' AND crawl_id IN "
        "(SELECT id FROM crawls WHERE site_id = :s AND status = 'running')"), {"s": site_id})
    await session.execute(text(
        "UPDATE crawls SET status = 'failed', finished_at = clock_timestamp() "
        "WHERE site_id = :s AND status = 'running'"), {"s": site_id})
    await session.execute(text("DELETE FROM sites WHERE id = :s"), {"s": site_id})
    return True


async def _start(session: AsyncSession, site_id: int, settings: Settings, *, force: bool) -> int | None:
    """Insert a running crawl and its seed job if the site is due (or `force`); None if not."""
    url = (await session.execute(text("SELECT url FROM sites WHERE id = :s"), {"s": site_id})).scalar_one_or_none()
    if url is None:
        raise LookupError(f"no site {site_id}")
    netloc = urlsplit(url).netloc
    crawl_id = (await session.execute(_START, {"site": site_id, "netloc": netloc, "force": force})).scalar_one_or_none()
    if crawl_id is not None:
        domain_id = await get_or_create_domain(session, netloc, settings.default_domain_delay)
        await enqueue_job(session, crawl_id=crawl_id, domain_id=domain_id, url=url, normalized_url=url,
                          kind=JobKind.page, depth=0, path_key=path_key(url))
    return crawl_id


async def schedule_due_sites(session: AsyncSession, settings: Settings) -> list[int]:
    """Start a crawl for every due site. Returns the new crawl ids. Does not commit:
    the caller commits all of them (and their seed jobs) together."""
    due = (await session.execute(text(f"SELECT s.id FROM sites s WHERE {_DUE} ORDER BY s.id"))).scalars().all()
    created = []
    for site_id in due:
        crawl_id = await _start(session, site_id, settings, force=False)
        if crawl_id is not None:
            created.append(crawl_id)
    return created


async def trigger_now(session: AsyncSession, site_id: int, settings: Settings) -> tuple[int, bool]:
    """Crawl this site now, due or not. Returns (crawl id, created); a site that is
    already crawling returns its running crawl with created=False. Does not commit."""
    crawl_id = await _start(session, site_id, settings, force=True)
    if crawl_id is not None:
        return crawl_id, True
    running = (await session.execute(
        text("SELECT id FROM crawls WHERE site_id = :s AND status = 'running'"), {"s": site_id})).scalar_one()
    return running, False


async def start_crawl(session: AsyncSession, seed_url: str, settings: Settings) -> int:
    """Crawl `seed_url` now, adding it as a site first if new. Returns the crawl id
    (the running one, if there is one). Does not commit."""
    url = normalize_url(seed_url)
    if url is None:
        raise ValueError(f"not a crawlable URL: {seed_url!r}")
    site_id = (await session.execute(text("SELECT id FROM sites WHERE url = :u ORDER BY id LIMIT 1"),
                                     {"u": url})).scalar()
    if site_id is None:
        site_id = (await add_site(session, url)).id
    crawl_id, _ = await trigger_now(session, site_id, settings)
    return crawl_id


async def run_scheduler(settings: Settings, stop: asyncio.Event) -> None:
    """Check for due sites every `scheduler_interval_seconds` until `stop` is set.
    Runs inside every worker process; any number of them is safe (see module docstring)."""
    while not stop.is_set():
        try:
            async with async_session() as session:
                created = await schedule_due_sites(session, settings)
                await session.commit()
            if created:
                log.info("scheduled crawls %s", created)
        except Exception:
            log.exception("scheduler pass failed; retrying next interval")
        try:
            await asyncio.wait_for(stop.wait(), settings.scheduler_interval_seconds)
        except TimeoutError:
            pass
