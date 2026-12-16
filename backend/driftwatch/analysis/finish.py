"""Everything that happens once when a crawl finishes, in one transaction (D17, D21, D22):
record its findings, compare them with the previous crawl, store its health score.
Called by whoever finalizes the crawl (the worker or the sweeper), in the same
transaction that sets it finished: a crash rolls all of it back together."""

from collections import Counter

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from driftwatch.analysis.compare import OPEN, compare_crawl
from driftwatch.analysis.findings import record_findings
from driftwatch.analysis.health import health_score


async def analyze_finished_crawl(session: AsyncSession, crawl_id: int) -> int:
    """Returns the crawl's health score. Idempotent; does not commit."""
    site_id = (await session.execute(text("SELECT site_id FROM crawls WHERE id = :c"), {"c": crawl_id})).scalar_one()
    await record_findings(session, crawl_id)
    by_status = await compare_crawl(session, site_id, crawl_id)
    counts = Counter(f.type for status in OPEN for f in by_status[status])
    pages = (await session.execute(
        text("SELECT count(*) FROM page_results WHERE crawl_id = :c AND kind = 'page'"), {"c": crawl_id})).scalar_one()
    score = health_score(counts, pages)
    await session.execute(text("UPDATE crawls SET health_score = :h WHERE id = :c"), {"h": score, "c": crawl_id})
    return score
