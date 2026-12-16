"""Pruning old crawls (D30): keep the newest N finished crawls of each site.

Deleting a crawl row cascades to its jobs, page results, findings, SSL checks
and content snapshots. Running crawls are never touched. At least two finished
crawls are always kept: the comparison (D21) reads the previous one, and
because carried findings (unverified, fixed) are copied into each crawl's own
rows, nothing older than the previous crawl is ever needed for it.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

MIN_KEEP = 2

_PRUNE = text(
    """
    DELETE FROM crawls c
     USING (SELECT id, row_number() OVER (PARTITION BY site_id ORDER BY id DESC) AS newest
              FROM crawls WHERE status = 'finished') ranked
     WHERE c.id = ranked.id AND ranked.newest > :keep
    """
)


async def prune_old_crawls(session: AsyncSession, *, keep: int) -> int:
    """Delete finished crawls beyond the newest `keep` per site. Returns how many. Does not commit."""
    if keep < MIN_KEEP:
        raise ValueError(f"keep must be at least {MIN_KEEP}: the comparison needs the previous crawl")
    return (await session.execute(_PRUNE, {"keep": keep})).rowcount
