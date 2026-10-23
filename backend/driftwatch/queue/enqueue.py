from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from driftwatch.models import Domain, Job, JobKind


async def get_or_create_domain(session: AsyncSession, host: str, default_delay: float) -> int:
    """Return the id of the domain row for `host`, creating it if needed. Safe under concurrency.

    `ON CONFLICT DO NOTHING` would return no row when the domain already exists, so we use
    a no-op `DO UPDATE` instead: it makes Postgres hand back the existing id either way.
    """
    stmt = (
        insert(Domain)
        .values(host=host, delay_seconds=default_delay)
        .on_conflict_do_update(index_elements=[Domain.host], set_={"host": host})
        .returning(Domain.id)
    )
    return (await session.execute(stmt)).scalar_one()


async def enqueue_job(
    session: AsyncSession,
    *,
    crawl_id: int,
    domain_id: int,
    url: str,
    normalized_url: str,
    kind: JobKind,
    depth: int,
    path_key: str,
) -> int | None:
    """Insert a pending job. Returns its id, or None if this crawl already has that URL.

    Dedup lives in the database: UNIQUE (crawl_id, normalized_url). If two workers insert the
    same URL at once, the second blocks on the first's uncommitted index entry; when the first
    commits, the second hits the conflict and `DO NOTHING` turns it into zero rows returned.
    The caller owns the transaction (this does not commit).
    """
    stmt = (
        insert(Job)
        .values(
            crawl_id=crawl_id,
            domain_id=domain_id,
            url=url,
            normalized_url=normalized_url,
            kind=kind,
            depth=depth,
            path_key=path_key,
            available_at=func.now(),
        )
        .on_conflict_do_nothing(constraint="uq_jobs_crawl_url")
        .returning(Job.id)
    )
    return (await session.execute(stmt)).scalar_one_or_none()
