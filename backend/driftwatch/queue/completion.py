"""Deciding that a crawl is finished.

A crawl is finished when none of its jobs is open (`pending` or `running`) and it has at
least one job. That condition is *stable*: only a running job can create new jobs (its
children are enqueued in the same transaction that marks it done), so once there are no
open jobs there never will be again. A reader that sees "no open jobs" is therefore always
right, and one that sees "open jobs" is merely early. The one race (two workers finish the
last two jobs at the same instant, each still sees the other's job as running) only causes a
*missed* detection, never a wrong one; the periodic sweep in `finalize_idle_crawls` catches it.

Finalizing is a conditional UPDATE (`WHERE status = 'running'`), so when several callers race,
the row lock lets exactly one of them change it and the rest match zero rows.
Neither function commits; the caller owns the transaction.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_IDLE = """
    status = 'running'
    AND EXISTS (SELECT 1 FROM jobs j WHERE j.crawl_id = crawls.id)
    AND NOT EXISTS (SELECT 1 FROM jobs j
                     WHERE j.crawl_id = crawls.id AND j.status IN ('pending', 'running'))
"""

_FINALIZE_ONE = text(
    f"UPDATE crawls SET status = 'finished', finished_at = clock_timestamp() "
    f"WHERE id = :crawl_id AND {_IDLE} RETURNING id"
)

_FINALIZE_ALL = text(
    f"UPDATE crawls SET status = 'finished', finished_at = clock_timestamp() "
    f"WHERE {_IDLE} RETURNING id"
)


async def finalize_if_idle(session: AsyncSession, crawl_id: int) -> bool:
    """True iff this call is the one that finished the crawl."""
    result = await session.execute(_FINALIZE_ONE, {"crawl_id": crawl_id})
    return result.scalar_one_or_none() is not None


async def finalize_idle_crawls(session: AsyncSession) -> list[int]:
    """The sweeper: finish every running crawl that has gone idle. Returns their ids."""
    return [row.id for row in (await session.execute(_FINALIZE_ALL)).all()]
